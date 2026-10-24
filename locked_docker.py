"""Harbor sandbox: local Docker with an enforced "agent reaches only the model" network policy.

Harbor's own Docker egress control needs nftables kernel features that Docker
Desktop and Docker Sandboxes VMs lack, so tasks that declare
`[agent] network_mode = "no-network"` (SWE-bench Pro V2's locked protocol) are
rejected there. This sandbox enforces the same policy with plain Docker
networking, no kernel features required:

* `public`      : the task's normal compose network (internet access).
* `no-network`  : main container moved onto a Docker `--internal` network that
                  has no route out and no external DNS.
* `allowlist`   : same internal network plus a relay container per allowed host
                  (`host:port` listeners via socat). Only names given with
                  `--ek relays=...` can be allowed; anything else is rejected,
                  so Harbor never runs a trial under a weaker policy.

Use:

    harbor run -p v2/tasks -e muxbench.locked_docker:LockedDocker \
      --ek relays=modelrelay:49317=host.docker.internal:49317 \
      --allow-agent-host modelrelay ...

`relays` is a comma-separated list of `alias:port=target_host:target_port`. The
agent then calls `http://modelrelay:49317/v1`. Every switch is logged to the
trial's `agent/network_policy.jsonl` for the run record.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone
from typing import Any

from harbor.environments.capabilities import EnvironmentCapabilities
from harbor.environments.docker.docker import DockerEnvironment
from harbor.models.task.config import NetworkMode, NetworkPolicy

RELAY_IMAGE = "alpine/socat:latest"


def _parse_relays(spec: str | list[str] | None) -> list[tuple[str, int, str, int]]:
    """'alias:port=host:port,...' -> [(alias, port, host, port)]."""
    if not spec:
        return []
    items = spec if isinstance(spec, list) else str(spec).split(",")
    relays = []
    for item in items:
        item = item.strip()
        if not item:
            continue
        left, _, right = item.partition("=")
        alias, _, lport = left.rpartition(":")
        thost, _, tport = right.rpartition(":")
        if not (alias and lport.isdigit() and thost and tport.isdigit()):
            raise ValueError(f"relays entry must be alias:port=host:port (got {item!r})")
        relays.append((alias.lower(), int(lport), thost, int(tport)))
    return relays


class LockedDocker(DockerEnvironment):
    """Docker sandbox whose network policy is enforced with an internal network + relays."""

    def __init__(self, *args: Any, relays: str | list[str] | None = None, **kwargs: Any) -> None:
        self._relays = _parse_relays(relays)
        super().__init__(*args, **kwargs)
        # Never use Harbor's nftables sidecar; this class enforces policy itself.
        self._enable_egress_control = False
        self._locked_net: str | None = None
        self._relay_containers: list[str] = []
        self._public_networks: list[str] = []
        self._applied: NetworkMode = NetworkMode.PUBLIC
        # Unique per environment: session ids are long and get truncated, so two
        # parallel trials of similar tasks could otherwise share a network/relay.
        self._lock_id = f"hblock-{uuid.uuid4().hex[:12]}"

    @staticmethod
    def type() -> str:  # shown in results/logs
        return "locked-docker"

    @property
    def capabilities(self) -> EnvironmentCapabilities:
        base = super().capabilities
        return base.model_copy(update={
            "disable_internet": True,
            "network_allowlist": True,
            "network_allowlist_hostnames": True,
            "dynamic_network_policy": True,
            "stream": False,
        })

    def validate_network_policy_support(self, network_policy: NetworkPolicy | None = None) -> None:
        policy = network_policy or self.network_policy
        super().validate_network_policy_support(policy)
        if policy.network_mode == NetworkMode.ALLOWLIST:
            known = {alias for alias, *_ in self._relays}
            unknown = [h for h in policy.allowed_hosts if h not in known]
            if unknown:
                raise ValueError(
                    f"locked-docker can only allow relay aliases {sorted(known)}; "
                    f"not enforceable: {unknown}. Add them with --ek relays=alias:port=host:port."
                )

    # ------------------------------------------------------------- lifecycle

    async def start(self, force_build: bool):
        await super().start(force_build)
        if self.network_policy.network_mode != NetworkMode.PUBLIC:
            await self._apply_network_policy(self.network_policy)
        self._log({"event": "start", "baseline": self.network_policy.network_mode.value})

    async def stop(self, delete: bool):
        try:
            await self._teardown_lock()
        finally:
            await super().stop(delete)

    # ---------------------------------------------------------------- policy

    async def _apply_network_policy(self, network_policy: NetworkPolicy) -> None:
        mode = network_policy.network_mode
        if mode == NetworkMode.PUBLIC:
            await self._unlock()
        else:
            allowed = network_policy.allowed_hosts if mode == NetworkMode.ALLOWLIST else []
            await self._lock(allowed)
        self._applied = mode
        self._log({"event": "policy", "mode": mode.value,
                   "allowed_hosts": list(network_policy.allowed_hosts or [])})

    async def _docker(self, *args: str, check: bool = True) -> str:
        proc = await asyncio.create_subprocess_exec(
            *self._engine_cmd(*args), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await proc.communicate()
        text = out.decode(errors="replace").strip()
        if check and proc.returncode != 0:
            raise RuntimeError(f"docker {' '.join(args)} failed ({proc.returncode}): {text[-500:]}")
        return text

    async def _main_container(self) -> str:
        out = (await self._run_docker_compose_command(["ps", "-q", "main"])).stdout or ""
        cid = out.strip().splitlines()[-1].strip() if out.strip() else ""
        if not cid:
            raise RuntimeError("locked-docker: main container not found")
        return cid

    async def _container_networks(self, cid: str) -> list[str]:
        raw = await self._docker("inspect", "-f", "{{json .NetworkSettings.Networks}}", cid)
        return list(json.loads(raw or "{}").keys())

    async def _lock(self, allowed: list[str]) -> None:
        cid = await self._main_container()
        name = self._lock_id
        if self._locked_net is None:
            await self._docker("network", "create", "--internal", "--label", f"harbor.session={self.session_id}", name)
            self._locked_net = name
        # Relays first, so the alias resolves the moment the agent runs.
        for alias, lport, thost, tport in self._relays:
            if alias not in allowed:
                continue
            rname = f"{name}-{alias}"
            if rname in self._relay_containers:
                continue
            await self._docker("run", "-d", "--rm", "--name", rname,
                               "--add-host", "host.docker.internal:host-gateway",
                               RELAY_IMAGE, f"TCP-LISTEN:{lport},fork,reuseaddr", f"TCP:{thost}:{tport}")
            await self._docker("network", "connect", "--alias", alias, name, rname)
            self._relay_containers.append(rname)
        current = await self._container_networks(cid)
        if name not in current:
            await self._docker("network", "connect", name, cid)
        for net in current:
            if net != name:
                await self._docker("network", "disconnect", "-f", net, cid)
                if net not in self._public_networks:
                    self._public_networks.append(net)
        # Prove the path from the agent's own container before the agent starts.
        await self._wait_relays_ready([a for a, *_ in self._relays if a in allowed])
        # Relays for hosts no longer allowed are removed (allowlist narrowed).
        for rname in list(self._relay_containers):
            alias = rname.rsplit("-", 1)[-1]
            if alias not in allowed:
                await self._docker("rm", "-f", rname, check=False)
                self._relay_containers.remove(rname)

    async def _wait_relays_ready(self, aliases: list[str], timeout: float = 90) -> None:
        """Block until every allowed relay accepts TCP from the main container.

        Checked from inside the task container itself (bash /dev/tcp, no tools
        needed), so a missing alias or a relay still starting can never surface
        as a model connection error during the agent run.
        """
        for alias in aliases:
            port = next(p for a, p, *_ in self._relays if a == alias)
            probe = f"timeout 3 bash -c 'exec 3<>/dev/tcp/{alias}/{port}' 2>&1 && echo RELAY_OK"
            deadline = asyncio.get_running_loop().time() + timeout
            while True:
                result = await self.exec(command=probe, user="root", timeout_sec=10)
                if "RELAY_OK" in (result.stdout or ""):
                    break
                if asyncio.get_running_loop().time() > deadline:
                    raise RuntimeError(
                        f"locked-docker: relay {alias}:{port} unreachable from the task "
                        f"container after {timeout}s: {(result.stdout or '')[-200:]}")
                await asyncio.sleep(1)

    async def _unlock(self) -> None:
        if self._locked_net is None:
            return
        cid = await self._main_container()
        current = await self._container_networks(cid)
        for net in self._public_networks:
            if net not in current:
                await self._docker("network", "connect", net, cid)
        if self._locked_net in current:
            await self._docker("network", "disconnect", "-f", self._locked_net, cid)

    async def _teardown_lock(self) -> None:
        for rname in self._relay_containers:
            await self._docker("rm", "-f", rname, check=False)
        self._relay_containers.clear()
        if self._locked_net:
            try:
                cid = await self._main_container()
                await self._docker("network", "disconnect", "-f", self._locked_net, cid, check=False)
            except Exception:
                pass
            await self._docker("network", "rm", self._locked_net, check=False)
            self._locked_net = None

    def _log(self, record: dict[str, Any]) -> None:
        try:
            path = self.trial_paths.agent_dir / "network_policy.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            record = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **record}
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\n")
        except Exception:
            pass
