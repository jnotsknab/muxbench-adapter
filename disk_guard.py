"""Harbor job plugin: clean up after every trial, and stop the run if free disk keeps shrinking.

Works with any agent (not only Mux):

    harbor run ... --plugin muxbench.disk_guard:DiskGuard \
      --pk max_drift_pct=10 --pk min_free_gb=40

After EACH trial ends (Harbor's own `--delete` cleanup has already run):

1. Cleanup. Harbor removes the image it built for the trial (`hb__...`), the
   containers and the volumes, but keeps the base image the task's Dockerfile
   starts FROM. Those are 5-15 GB each on SWE-bench Pro. The plugin removes a
   task's base image once no other queued or running trial in the job needs it
   (task images are removed even when pre-pulled; other images that existed before the job are never touched), then prunes
   stopped containers, dangling images, unused networks and volumes, and build
   cache older than `build_cache_age`.
2. Measure. "Available" = free space on the host disk that holds Docker's data
   + free space inside Docker's own data disk (Docker Desktop's VHDX grows but
   never shrinks, so host free space alone would look like a leak). Before and
   after numbers go to `<job_dir>/disk_guard.jsonl`.
3. Check. After `warmup_trials` trials, if available space is more than
   `max_drift_pct` percent below the baseline taken at job start, or below
   `min_free_gb`, and `abort` is true, the job is stopped: running trials are
   cancelled (recorded as cancelled; `harbor job resume -p <job_dir>` continues
   later). With `abort=false` it only logs the trip.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from harbor.job import Job
    from harbor.models.job.result import JobResult
    from harbor.trial.hooks import TrialHookEvent

logger = logging.getLogger(__name__)

GB = 1024**3
_PROBE_IMAGE = "alpine:3.20"


def _bool(value: Any) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes", "on")


async def _run(*args: str, timeout: float = 600) -> tuple[int, str]:
    """Run a command without a shell. Never raises: (-1, error) on failure."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return proc.returncode or 0, out.decode(errors="replace")
    except Exception as exc:
        return -1, f"{type(exc).__name__}: {exc}"


def _dockerfile_base_image(task_dir: Path) -> str | None:
    """Image named by the last FROM in environment/Dockerfile (the runtime stage)."""
    path = task_dir / "environment" / "Dockerfile"
    try:
        base = None
        for line in path.read_text(errors="replace").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0].upper() == "FROM":
                base = next((p for p in parts[1:] if not p.startswith("--")), None)
        return base
    except OSError:
        return None


def _task_image(config: Any) -> str | None:
    """The image a trial pulls: task.toml docker_image, else the Dockerfile FROM."""
    path = getattr(getattr(config, "task", None), "path", None)
    if not path:
        return None
    task_dir = Path(path)
    try:
        import tomllib

        env = tomllib.loads((task_dir / "task.toml").read_text()).get("environment", {})
        if env.get("docker_image"):
            return env["docker_image"]
    except Exception:
        pass
    return _dockerfile_base_image(task_dir)


class DiskGuard:
    """Per-trial Docker cleanup plus a free-disk drift circuit breaker."""

    def __init__(
        self,
        max_drift_pct: float | str = 10.0,
        min_free_gb: float | str = 30.0,
        warmup_trials: int | str = 3,
        abort: bool | str = True,
        remove_task_images: bool | str = True,
        build_cache_age: str = "24h",
        host_path: str | None = None,
        **_: Any,
    ) -> None:
        self.max_drift_pct = float(max_drift_pct)
        self.min_free_gb = float(min_free_gb)
        self.warmup_trials = int(warmup_trials)
        self.abort = _bool(abort)
        self.remove_task_images = _bool(remove_task_images)
        self.build_cache_age = str(build_cache_age)
        self.host_path = host_path or (
            os.path.join(os.environ.get("LOCALAPPDATA", ""), "Docker")
            if os.name == "nt"
            else "/var/lib/docker"
        )
        self._log_path: Path | None = None
        self._baseline: dict[str, Any] | None = None
        self._ended = 0
        self._lock = asyncio.Lock()
        self._tripped = False
        self._preexisting: set[str] = set()
        self._image_refs: dict[str, int] = {}

    # ---------------------------------------------------------------- lifecycle

    async def on_job_start(self, job: Job) -> None:
        from harbor.trial.hooks import TrialEvent

        self._log_path = Path(job.job_dir) / "disk_guard.jsonl"
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        rc, out = await _run("docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}")
        self._preexisting = set(out.split()) if rc == 0 else set()
        for config in getattr(job, "_remaining_trial_configs", None) or []:
            image = _task_image(config)
            if image:
                self._image_refs[image] = self._image_refs.get(image, 0) + 1
        # Task images are this job's to clean up even if they were pre-pulled
        # before the job started; only unrelated images stay protected.
        self._preexisting -= set(self._image_refs)
        job.add_hook(TrialEvent.END, self._on_trial_end)
        self._baseline = await self._measure()
        self._write({"event": "baseline", **self._baseline, "settings": self._settings(),
                     "task_images": len(self._image_refs)})
        logger.info("DiskGuard baseline: %.1f GB available", self._baseline["available_gb"])

    async def on_job_end(self, job_result: JobResult) -> None:
        final = await self._measure()
        self._write({"event": "job_end", **final, "trials": self._ended,
                     "drift_pct": self._drift_pct(final), "tripped": self._tripped})

    # ------------------------------------------------------------------ trials

    async def _on_trial_end(self, event: TrialHookEvent) -> None:
        async with self._lock:  # one cleanup at a time; prunes are not concurrency-safe
            self._ended += 1
            before = await self._measure()
            removed = await self._cleanup(event.config)
            after = await self._measure()
            drift = self._drift_pct(after)
            reason = self._trip_reason(after, drift)
            self._write({
                "event": "trial_end", "trial": event.trial_name, "n": self._ended,
                "available_gb_before": before["available_gb"],
                "available_gb_after": after["available_gb"],
                "freed_gb": round(after["available_gb"] - before["available_gb"], 2),
                "host_free_gb": after["host_free_gb"],
                "docker_inner_free_gb": after["docker_inner_free_gb"],
                "docker_images_gb": after["docker_images_gb"],
                "drift_pct": drift, "removed": removed,
                **({"trip": reason} if reason else {}),
            })
            if reason and self.abort and not self._tripped:
                self._tripped = True
                logger.error("DiskGuard stopping the job: %s", reason)
                self._write({"event": "abort", "reason": reason})
                self._cancel_trials(reason)

    def _trip_reason(self, after: dict[str, Any], drift: float) -> str | None:
        if after["available_gb"] < self.min_free_gb:
            return f"available {after['available_gb']:.1f} GB is below min_free_gb={self.min_free_gb}"
        if self._ended > self.warmup_trials and drift > self.max_drift_pct:
            base = (self._baseline or {}).get("available_gb", 0)
            return (f"available space is {drift:.1f}% below the {base:.1f} GB baseline "
                    f"(max_drift_pct={self.max_drift_pct})")
        return None

    def _drift_pct(self, current: dict[str, Any]) -> float:
        base = (self._baseline or {}).get("available_gb") or 0
        if base <= 0:
            return 0.0
        return round(max(0.0, base - current["available_gb"]) / base * 100, 2)

    @staticmethod
    def _cancel_trials(reason: str) -> None:
        """Cancel every trial task. Raising from a hook would fail only one trial."""
        current = asyncio.current_task()
        for task in asyncio.all_tasks():
            if task is current or task.done():
                continue
            name = getattr(task.get_coro(), "__qualname__", "")
            if name.endswith(("_run_trial", "_execute_trial_with_retries")):
                task.cancel(f"DiskGuard: {reason}")

    # ----------------------------------------------------------------- cleanup

    async def _cleanup(self, config: Any) -> list[str]:
        removed: list[str] = []
        image = _task_image(config)
        if image in self._image_refs:
            self._image_refs[image] -= 1
        if (self.remove_task_images and image and image not in self._preexisting
                and self._image_refs.get(image, 0) <= 0):
            rc, _ = await _run("docker", "image", "rm", image)
            if rc == 0:
                removed.append(f"image {image}")
        for args in (
            ("docker", "container", "prune", "-f"),
            ("docker", "image", "prune", "-f"),
            ("docker", "network", "prune", "-f"),
            ("docker", "volume", "prune", "-f"),
            ("docker", "builder", "prune", "-f", "--filter", f"until={self.build_cache_age}"),
        ):
            rc, out = await _run(*args)
            if rc == 0 and "reclaimed space: 0B" not in out:
                removed.append(f"{args[1]} prune")
        return removed

    # ----------------------------------------------------------------- measure

    async def _measure(self) -> dict[str, Any]:
        host_free = shutil.disk_usage(self.host_path).free if os.path.exists(self.host_path) else 0
        inner_free = await self._docker_inner_free() if os.name == "nt" else 0
        images = await self._docker_images_bytes()
        available = host_free + inner_free
        return {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "available_gb": round(available / GB, 2),
            "host_free_gb": round(host_free / GB, 2),
            "docker_inner_free_gb": round(inner_free / GB, 2),
            "docker_images_gb": round(images / GB, 2),
        }

    @staticmethod
    async def _docker_images_bytes() -> int:
        rc, out = await _run("docker", "system", "df", "--format", "{{json .}}", timeout=120)
        if rc != 0:
            return 0
        for line in out.splitlines():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if row.get("Type") == "Images":
                return _parse_size(row.get("Size", "0B"))
        return 0

    @staticmethod
    async def _docker_inner_free() -> int:
        """Docker Desktop: free bytes inside the data VHDX that it already occupies on the host.

        The VHDX holds `size` bytes on the host; `used` of them are in use inside.
        `size - used` can be reused without growing the file, so it counts as
        available. (df's own 'avail' is the VHDX's 1 TB virtual size, which the
        host disk could never back, so it is not used.)
        """
        rc, out = await _run(
            "docker", "run", "--rm", "--privileged", "--pid=host", _PROBE_IMAGE,
            "nsenter", "-t", "1", "-m", "--", "df", "-B1", "--output=used", "/var/lib/docker",
            timeout=180,
        )
        nums = [ln.strip() for ln in out.splitlines() if ln.strip().isdigit()] if rc == 0 else []
        if not nums:
            return 0
        used = int(nums[-1])
        vhdx = Path(os.environ.get("LOCALAPPDATA", "")) / "Docker" / "wsl" / "disk" / "docker_data.vhdx"
        size = vhdx.stat().st_size if vhdx.exists() else 0
        return max(0, size - used)

    # ------------------------------------------------------------------ output

    def _settings(self) -> dict[str, Any]:
        return {
            "max_drift_pct": self.max_drift_pct, "min_free_gb": self.min_free_gb,
            "warmup_trials": self.warmup_trials, "abort": self.abort,
            "remove_task_images": self.remove_task_images,
            "build_cache_age": self.build_cache_age, "host_path": self.host_path,
        }

    def _write(self, record: dict[str, Any]) -> None:
        record.setdefault("ts", datetime.now(timezone.utc).isoformat(timespec="seconds"))
        if self._log_path is None:
            return
        try:
            with self._log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\n")
        except OSError:
            logger.debug("DiskGuard could not write %s", self._log_path, exc_info=True)


def _parse_size(text: str) -> int:
    """'12.4GB' / '512MB' / '0B' -> bytes (docker reports decimal units)."""
    text = (text or "0B").strip().upper()
    for unit, factor in (("TB", 1e12), ("GB", 1e9), ("MB", 1e6), ("KB", 1e3), ("B", 1)):
        if text.endswith(unit):
            try:
                return int(float(text[: -len(unit)]) * factor)
            except ValueError:
                return 0
    return 0
