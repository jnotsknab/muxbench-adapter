"""Harbor installed-agent adapter for mux-swarm.

Runs mux-swarm headlessly inside Terminal-Bench task containers:

    harbor run -d terminal-bench/terminal-bench-2-1 \
      --agent "muxbench.mux_swarm:MuxSwarmAgent" \
      -m anthropic/claude-opus-4-8 \
      --ae MUX_BENCH_API_KEY=$ANTHROPIC_API_KEY \
      -l 1

Model routing: harbor's -m is provider/model. The provider picks the
OpenAI-compatible endpoint (mux's chat client is OpenAI-compatible); the bare
model id is written into a bench Swarm.json. NOTE: mux's one-shot
`--goal --agent` path resolves the model from Swarm.json (App.cs
HandleParsedRun), NOT from the `--model` CLI override, which is why this
adapter regenerates BenchSwarm.json per run instead of passing --model.

Agent kwargs (harbor --ak):
    --ak psub=true      enable parallel sub-agent delegation (--psub)
    --ak sub=true       enable sequential sub-agent delegation (--sub)
    --ak agent=CodeAgent    which Swarm.json agent runs the goal
    --ak endpoint=...   explicit OpenAI-compatible endpoint (overrides provider map)

NOTE: --ultra and --giga are intentionally NOT exposed: ultra sets ShouldPlan
(plan mode) and giga's orchestration path raises blocking confirm prompts,
which would wedge a headless container run. Multi-agent lift is measured via
baseline vs --ak sub=true vs --ak psub=true.
"""

import json
import os
import re
import shlex
from pathlib import Path
try:
    import tomllib  # py3.11+ (Harbor venv is 3.13)
except Exception:  # pragma: no cover
    tomllib = None
from typing import override

from harbor.agents.installed.base import (
    BaseInstalledAgent,
    CliFlag,
    with_prompt_template,
)
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext

# Pinned to a fixed release tag (was releases/latest) so every trial in a run
# gets the IDENTICAL binary - reproducibility + no mid-run drift if a new
# release publishes. MUX_MIRROR_URL serves the same tarball from the bench
# filter host over Tailscale (near-instant, no GitHub round-trip / rate limit /
# network blip in setup); GitHub is the fallback. MUX_TARBALL_SHA256 gates
# integrity of whichever source served it.
MUX_RELEASE_TAG = "v0.12.3-alpha"
MUX_TARBALL_NAME = "mux-swarm-v0.12.3-alpha-linux-x64.tar.gz"
MUX_TARBALL_SHA256 = "146ba001550695087190f93d64fd15658407f64d659f762b0471ea39563947f0"
MUX_MIRROR_URL = "http://100.112.94.48:8321/" + MUX_TARBALL_NAME
RELEASE_URL = (
    "https://github.com/jnotsknab/mux-swarm/releases/download/"
    + MUX_RELEASE_TAG + "/mux-swarm-linux-x64.tar.gz"
)

MUX_HOME = "/installed-agent/mux"
MUX_LOG = "/logs/agent/mux-ndjson.log"

# Bash retry-with-backoff for transient network operations during install().
# The 5 no-reward trials in the n=2 baseline (2 NetworkConnectionError, 3
# AgentSetupTimeoutError) all died in setup before any tool call. apt/curl
# blips are transient; retrying the network step in-container recovers them
# without touching Harbor's trial layer. `_retry <n> <sleep0> -- <cmd...>`
# runs cmd, and on failure retries up to n times with linearly growing sleep.
MUX_RETRY_SH = (
    "_retry() { n=$1; s=$2; shift 3; i=1; "
    "while true; do \"$@\" && return 0; rc=$?; "
    "if [ $i -ge $n ]; then return $rc; fi; "
    "echo \"[install] attempt $i failed (rc=$rc); retrying in $((s*i))s\" >&2; "
    "sleep $((s*i)); i=$((i+1)); done; }; "
)


def _format_time_budget(seconds: float | None) -> str:
    """Human-readable time budget for the prompt template (e.g. "30 minutes").

    Returns an empty string when no budget is known so the template can omit
    the deadline section gracefully.
    """
    if not seconds or seconds <= 0:
        return ""
    seconds = int(seconds)
    if seconds < 90:
        return f"{seconds} seconds"
    minutes = seconds // 60
    if minutes < 60:
        rem = seconds % 60
        return f"{minutes} minutes" if rem == 0 else f"{minutes} minutes {rem} seconds"
    hours = minutes // 60
    rem_min = minutes % 60
    return f"{hours} hour{'s' if hours != 1 else ''}" + (
        f" {rem_min} minutes" if rem_min else ""
    )

# Keep reasoning configuration explicit and identical for every model-bearing
# benchmark role. This maps to Microsoft.Extensions.AI ReasoningEffort.High.
HIGH_REASONING_MODEL_OPTS = {
    "reasoning": {"effort": "high", "output": "full"},
}

# Dependency-free MCP stdio stub. mux's MCP init gate requires >=1 EXTERNAL
# server to connect (native-runtime-tools entries are excluded from the count;
# zero external successes = hard exit even with --mcp-strict false, verified
# in App.cs InitMcpServersAsync). Real tooling comes from the native
# Filesystem/Shell tools; this stub only exists to satisfy the gate.
MCP_STUB = r"""#!/usr/bin/env python3
import sys, json

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        msg = json.loads(line)
    except Exception:
        continue
    mid = msg.get("id")
    method = msg.get("method", "")
    if mid is None:
        continue
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": msg.get("params", {}).get("protocolVersion", "2025-06-18"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "bench-stub", "version": "0.1.0"}}})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": mid, "result": {"tools": [{
            "name": "ping",
            "description": "Health check; returns pong.",
            "inputSchema": {"type": "object", "properties": {}}}]}})
    elif method == "tools/call":
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "content": [{"type": "text", "text": "pong"}], "isError": False}})
    elif method == "ping":
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
    else:
        send({"jsonrpc": "2.0", "id": mid,
              "error": {"code": -32601, "message": "Method not found: " + method}})
"""

# Validate mux's NDJSON completion contract. Mux can currently emit a fatal API
# error and still exit zero; without this check Harbor runs the verifier against
# an untouched container and records a misleading reward=0 instead of an agent
# infrastructure error.
RUN_VALIDATOR = r"""#!/usr/bin/env python3
import json
import re
import sys
from pathlib import Path

log_path = Path(sys.argv[1])
if not log_path.exists():
    print("Mux run validation failed: NDJSON log is missing", file=sys.stderr)
    raise SystemExit(75)

turn_started = False
turn_ended = False
errors = []
totals = []
usage_re = re.compile(r"Total Tokens: ([\d,]+)")
fatal_re = re.compile(
    r"Retry failed|Connection (?:timed out|refused|closed)|API Error|"
    r"rate.?limit|overloaded|unauthorized|forbidden|no response",
    re.IGNORECASE,
)

for raw_line in log_path.read_text(errors="replace").splitlines():
    try:
        event = json.loads(raw_line)
    except json.JSONDecodeError:
        continue
    event_type = event.get("type")
    if event_type == "agent_turn_start":
        turn_started = True
    elif event_type == "agent_turn_end":
        turn_ended = True
    elif event_type == "error":
        errors.append(str(event.get("message", "unknown mux error")))
    message = str(event.get("message", ""))
    if match := usage_re.search(message):
        totals.append(int(match.group(1).replace(",", "")))

fatal_errors = [message for message in errors if fatal_re.search(message)]
reasons = []
if not turn_started:
    reasons.append("no agent turn started")
if not turn_ended:
    reasons.append("agent turn did not complete")
if totals and max(totals) == 0:
    reasons.append("provider returned zero tokens")
if fatal_errors:
    reasons.extend(fatal_errors)

if reasons:
    print("Mux run validation failed: " + " | ".join(reasons), file=sys.stderr)
    raise SystemExit(75)
"""

# Known OpenAI-compatible endpoints per provider prefix (harbor -m provider/model).
PROVIDER_ENDPOINTS = {
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com/v1",  # Anthropic's OpenAI-compat surface
    "openrouter": "https://openrouter.ai/api/v1",
    "xai": "https://api.x.ai/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "mistral": "https://api.mistral.ai/v1",
}

# Fallback host env keys per provider, used when MUX_BENCH_API_KEY isn't set.
PROVIDER_KEY_ENV = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "xai": "XAI_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "mistral": "MISTRAL_API_KEY",
}


def _bench_config(endpoint: str) -> str:
    """Config.json scoped to the bench container: native tools only, one provider,
    setupCompleted so the interactive setup gate never fires."""
    return json.dumps(
        {
            "setupCompleted": True,
            "isUsingDockerForExec": False,
            "mcpServers": {
                "Filesystem": {
                    "type": "stdio",
                    "command": "native-runtime-tools",
                    "enabled": True,
                },
                "Shell": {
                    "type": "stdio",
                    "command": "native-runtime-tools",
                    "enabled": True,
                },
                # Satisfies the >=1-external-MCP init gate (see MCP_STUB note).
                "BenchStub": {
                    "type": "stdio",
                    "command": "python3",
                    "args": [f"{MUX_HOME}/mcp_stub.py"],
                    "enabled": True,
                },
            },
            "llmProviders": [
                {
                    "name": "bench",
                    "enabled": True,
                    "apiKeyEnvVar": "MUX_BENCH_API_KEY",
                    "endpoint": endpoint,
                }
            ],
            "filesystem": {
                "allowedPaths": ["/app", "/tmp", MUX_HOME],
                "sandboxPath": "/app",
            },
        },
        indent=2,
    )


def _bench_swarm(model: str, agent: str) -> str:
    """Swarm.json scoped to the bench run. The one-shot --goal --agent path takes
    the model from agents[].model (fallback: orchestrator.model), so every model
    slot points at the bench model to keep routing deterministic."""
    return json.dumps(
        {
            # Mirror production limits; never let the harness be the ceiling.
            # maxToolIterationsPerTurn high + maxAutoContinuesPerTurn 50 prevent
            # premature turn termination (tool-cap or finish_reason=length).
            # FIX 2026-07-16: was 3. The 0.12.3 binary treats an exhausted auto-continue cap as a turn-ender that emits an interactive 'type continue to resume' prompt; in headless --stdio --goal < /dev/null there is no stdin so the turn dead-stops with the deliverable unwritten (regex-chess zeroed both attempts, 0/173 old vs 2/178 new). Real ceiling is the task wall-clock timeout + maxToolIterationsPerTurn, so a high cap cannot run away. Durable headless code fix tracked for v0.12.4.
            # The real wall-clock ceiling is each task's immutable task.toml timeout.
            "executionLimits": {
                "maxOrchestratorIterations": 15,
                "maxSubAgentIterations": 8,
                "maxSubTaskRetries": 4,
                "maxStuckCount": 3,
                "compactionCharBudget": 12000,
                "contextInjection": "full",
                "compactionMaxMessageChars": 5500,
                "activityTimeoutSeconds": 7200,
                "maxToolIterationsPerTurn": 10000,
                "maxAutoContinuesPerTurn": 50,
                "midTurnCompaction": True,
            },
            "compactionAgent": {
                "model": model,
                "modelOpts": HIGH_REASONING_MODEL_OPTS,
                # Context-overflow guard. Opus 4.8 hard-errors at 1,000,000 input
                # tokens ("prompt is too long"); without a trigger the running
                # context grows unbounded on output-heavy tasks (video-processing,
                # gcode-to-text, chess-best-move all blew past 1M and errored).
                # Fire auto-compaction with headroom below the provider ceiling so
                # a long turn compacts instead of dying. memberAutoCompact mirrors
                # it for any delegated sub-agent context.
                "autoCompactTokenThreshold": 500000,
                "memberAutoCompactTokenThreshold": 500000,
            },
            # Populating visionAgent is what REGISTERS the analyze_image tool
            # (gated on SwarmConfig.VisionAgent.Model in the orchestrator). Point
            # it at the bench model (Opus 4.8 is multimodal) so image-bearing
            # tasks can inspect screenshots/plots/renders out-of-band; the call
            # is separate and never enters the agent's main context.
            "visionAgent": {
                "model": model,
                "modelOpts": HIGH_REASONING_MODEL_OPTS,
            },
            "singleAgent": {
                "name": "MuxAgent",
                "promptPath": "Prompts/Agents/chat_prompt.md",
                "model": model,
                "modelOpts": HIGH_REASONING_MODEL_OPTS,
                "mcpServers": ["Filesystem", "Shell", "BenchStub"],
                "skillPatterns": [],
            },
            "orchestrator": {
                "promptPath": "Prompts/Agents/orchestrator.md",
                "model": model,
                "modelOpts": HIGH_REASONING_MODEL_OPTS,
            },
            "agents": [
                {
                    "name": agent,
                    "description": "Software engineering and terminal-task execution.",
                    "promptPath": "Prompts/Agents/code_agent.md",
                    "model": model,
                    "modelOpts": HIGH_REASONING_MODEL_OPTS,
                    "mcpServers": ["Filesystem", "Shell", "BenchStub"],
                    "skillPatterns": [],
                    "canDelegate": True,
                }
            ],
        },
        indent=2,
    )


def _mux_run_command(instruction: str, agent: str, extra_flags: str) -> str:
    """Build the direct headless command for the natively fixed release."""
    mux_command = (
        f"{MUX_HOME}/MuxSwarm "
        "--stdio "
        f"--agent {shlex.quote(agent)} "
        f"{extra_flags}"
        "--mcp-strict false "
        "--workspace /app "
        f"--cfg {MUX_HOME}/BenchConfig.json "
        f"--swarmcfg {MUX_HOME}/BenchSwarm.json "
        f"--goal {shlex.quote(instruction)}"
    )
    return (
        "set +e; cd /app 2>/dev/null || cd /; "
        f"{mux_command} < /dev/null > {MUX_LOG} 2>&1; mux_rc=$?; "
        f"python3 {MUX_HOME}/validate_mux_run.py {MUX_LOG}; validator_rc=$?; "
        "if [ $validator_rc -eq 0 ]; then exit 0; fi; "
        f"tail -n 200 {MUX_LOG} >&2 2>/dev/null || true; "
        "if [ $mux_rc -ne 0 ]; then exit $mux_rc; fi; "
        "exit $validator_rc"
    )


class MuxSwarmAgent(BaseInstalledAgent):
    """Installs the mux-swarm release binary into the task container and runs
    each task as a one-shot headless goal (`--stdio --goal ... --agent ...`).
    Completion contract: the mux process exits when the goal finishes; Harbor
    then runs the task verifier."""

    # Rendered via build_cli_flags(); toggled with `harbor run --ak psub=true` etc.
    # --ultra/--giga deliberately excluded (plan-mode confirm prompts block headless).
    CLI_FLAGS = [
        CliFlag("psub", cli="--psub", type="bool"),
        CliFlag("sub", cli="--sub", type="bool"),
    ]

    def __init__(self, *args, agent: str = "CodeAgent", endpoint: str | None = None, **kwargs):
        # Harbor 0.18.0 passes `agent_timeout_sec` ONLY to the built-in Oracle
        # agent (trial.py _init_agent gates it on AgentName.ORACLE), never to a
        # custom import-path agent, so this pop is virtually always None for us.
        # We keep it as a best-case fast path, but the real value is recovered at
        # render time from the trial config.json + task.toml (see
        # _resolve_agent_timeout_sec). Surfacing the true ceiling lets the model
        # actually budget its wall-clock time instead of getting fallback text.
        self._agent_timeout_sec = kwargs.pop("agent_timeout_sec", None)
        # Default baseline prompt template (benchmark operating guidance) unless
        # the caller supplies their own via --ak prompt_template_path=... or
        # explicitly opts out with --ak prompt_template_path=none.
        ptp = kwargs.get("prompt_template_path")
        if ptp is None:
            bundled = Path(__file__).parent / "prompt_template.j2"
            if bundled.exists():
                kwargs["prompt_template_path"] = bundled
        elif str(ptp).lower() in ("none", "off", ""):
            kwargs["prompt_template_path"] = None
        super().__init__(*args, **kwargs)
        self._agent = agent
        self._endpoint_override = endpoint

    def _resolve_agent_timeout_sec(self) -> float | None:
        """Recover the resolved per-task agent wall-clock ceiling (seconds).

        Harbor 0.18.0 does not hand a custom import-path agent its timeout, so
        we reconstruct it exactly as trial.py does, reading only plain files that
        exist on the Harbor host by the time run()/render fires:
          - <logs_dir>.parent/config.json  -> task.name, task.ref, and any
            override/multiplier keys (omitted keys == Harbor defaults);
          - the cached task.toml -> [agent] timeout_sec (the base ceiling).
        Formula (mirrors trial._compute_agent_timeout_sec/_resolve_timeout_sec):
            base = agent.override_timeout_sec or task.timeout_sec
            resolved = min(base, max_timeout_sec or inf)
                       * (agent_timeout_multiplier if not None
                          else timeout_multiplier)
        Best-effort and defensive: any failure returns None so the caller falls
        back to the constructor kwarg and finally the template's generic branch.
        Never raises; a prompt-budget miss must never fail a trial.
        """
        try:
            if tomllib is None or not getattr(self, "logs_dir", None):
                return None
            cfg_path = Path(self.logs_dir).parent / "config.json"
            if not cfg_path.exists():
                return None
            cfg = json.loads(cfg_path.read_text())
            task = cfg.get("task", {}) or {}
            agent_cfg = cfg.get("agent", {}) or {}
            name = task.get("name")
            ref = str(task.get("ref", ""))
            if not name:
                return None
            digest = ref.split("sha256:", 1)[-1] if ref else ""

            # Locate the cached task.toml. Primary layout observed in Harbor 0.18:
            #   <cache>/harbor/tasks/packages/<task.name>/<digest>/task.toml
            # Try the standard cache roots, then glob by digest as a last resort.
            toml_path = None
            roots = []
            xdg = os.environ.get("XDG_CACHE_HOME")
            if xdg:
                roots.append(Path(xdg))
            roots.append(Path.home() / ".cache")
            for root in roots:
                cand = root / "harbor" / "tasks" / "packages" / name / digest / "task.toml"
                if cand.exists():
                    toml_path = cand
                    break
            if toml_path is None and digest:
                for root in roots:
                    base = root / "harbor" / "tasks" / "packages"
                    if not base.exists():
                        continue
                    hits = list(base.glob(f"**/{digest}/task.toml"))
                    if hits:
                        toml_path = hits[0]
                        break
            if toml_path is None:
                return None

            with open(toml_path, "rb") as fh:
                task_toml = tomllib.load(fh)
            base_sec = (task_toml.get("agent", {}) or {}).get("timeout_sec")
            override = agent_cfg.get("override_timeout_sec")
            base = override if override else base_sec
            if not base:
                return None
            max_sec = agent_cfg.get("max_timeout_sec")
            if max_sec:
                base = min(base, max_sec)
            atm = cfg.get("agent_timeout_multiplier")
            mult = atm if atm is not None else cfg.get("timeout_multiplier", 1.0)
            return float(base) * float(mult if mult is not None else 1.0)
        except Exception:
            return None

    @override
    def render_instruction(self, instruction: str) -> str:
        """Render the prompt template with an explicit, actionable time budget.

        Harbor's base render_prompt_template only exposes `instruction` (and
        uses StrictUndefined), so we render the Jinja2 template directly here to
        additionally expose `time_budget` (a human phrase, e.g. "30 minutes")
        and `time_budget_seconds`. This grounds the template's deadline guidance
        in the task's real ceiling instead of an abstract "timeout". If anything
        goes wrong, fall back to the base one-variable render so the adapter
        never fails a trial over prompt templating.
        """
        if not self._prompt_template_path:
            return instruction

        # Prefer the reconstructed ceiling (Harbor never gave us the kwarg); fall
        # back to the constructor value only if resolution failed.
        secs = self._resolve_agent_timeout_sec() or self._agent_timeout_sec
        try:
            from jinja2 import Environment

            template_text = Path(self._prompt_template_path).read_text()
            env = Environment()  # lenient: undefined -> empty, never raises
            return env.from_string(template_text).render(
                instruction=instruction,
                time_budget=_format_time_budget(secs),
                time_budget_seconds=(str(int(secs)) if secs else ""),
            )
        except Exception:
            from harbor.utils.templating import render_prompt_template

            return render_prompt_template(self._prompt_template_path, instruction)

    @staticmethod
    @override
    def name() -> str:
        return "mux-swarm"

    @override
    def get_version_command(self) -> str | None:
        return None  # no --version flag yet; version pinned below

    @override
    def version(self) -> str | None:
        return "0.12.1"

    def _split_model(self) -> tuple[str, str]:
        if not self.model_name or "/" not in self.model_name:
            raise ValueError(
                "Model name must be provider/model (e.g. anthropic/claude-opus-4-5); "
                f"got: {self.model_name!r}"
            )
        provider, model = self.model_name.split("/", 1)
        return provider.lower(), model

    def _resolve_endpoint(self, provider: str) -> str:
        if self._endpoint_override:
            return self._endpoint_override
        if env_ep := self._get_env("MUX_BENCH_ENDPOINT"):
            return env_ep
        if provider in PROVIDER_ENDPOINTS:
            return PROVIDER_ENDPOINTS[provider]
        raise ValueError(
            f"Unknown provider {provider!r}: pass --ak endpoint=<url> or "
            "--ae MUX_BENCH_ENDPOINT=<url>"
        )

    def _resolve_api_key(self, provider: str) -> str:
        if key := self._get_env("MUX_BENCH_API_KEY"):
            return key
        fallback = PROVIDER_KEY_ENV.get(provider)
        if fallback and (key := self._get_env(fallback)):
            return key
        raise ValueError(
            f"No API key: pass --ae MUX_BENCH_API_KEY=$KEY (or set {fallback or 'MUX_BENCH_API_KEY'})"
        )

    @override
    async def install(self, environment: BaseEnvironment) -> None:
        await self.exec_as_root(
            environment,
            command=(
                MUX_RETRY_SH +
                "missing=0; "
                "for cmd in curl tar gzip python3 git; do "
                "command -v $cmd >/dev/null 2>&1 || missing=1; done; "
                "python3 -m pip --version >/dev/null 2>&1 || missing=1; "
                "if [ $missing -ne 0 ]; then "
                "_retry 4 3 -- apt-get update -qq && "
                "_retry 4 3 -- apt-get install -y -qq curl ca-certificates tar gzip python3 "
                "python3-pip git; fi; "
                "if ! command -v uv >/dev/null 2>&1; then "
                "_retry 4 3 -- sh -c 'curl -LsSf https://astral.sh/uv/install.sh | "
                "env UV_INSTALL_DIR=/usr/local/bin sh'; fi"
            ),
            env={"DEBIAN_FRONTEND": "noninteractive"},
        )
        # The release tarball is the loose publish dir (MuxSwarm binary +
        # Configs/Context/Sessions/Prompts/Runtime/Skills). Extract, then
        # normalize: if the tar has a top-level dir, flatten it so the binary
        # always lands at MUX_HOME/MuxSwarm.
        await self.exec_as_root(
            environment,
            command=(
                MUX_RETRY_SH +
                f"mkdir -p {MUX_HOME} /tmp/mux-sandbox && "
                f"if [ ! -x {MUX_HOME}/MuxSwarm ]; then "
                f"  ( _retry 3 2 -- curl -fsSL {MUX_MIRROR_URL} -o /installed-agent/mux.tar.gz "
                f"    || _retry 4 5 -- curl -fsSL {RELEASE_URL} -o /installed-agent/mux.tar.gz ) && "
                f'  echo "{MUX_TARBALL_SHA256}  /installed-agent/mux.tar.gz" | sha256sum -c - && '
                f"  tar -xzf /installed-agent/mux.tar.gz -C {MUX_HOME} && "
                f"  BIN=$(find {MUX_HOME} -maxdepth 3 -type f -name MuxSwarm | head -1) && "
                f'  [ -n "$BIN" ] || {{ echo "MuxSwarm binary not found in tarball" >&2; exit 1; }} && '
                f'  if [ "$BIN" != "{MUX_HOME}/MuxSwarm" ]; then '
                f'    cp -a "$(dirname "$BIN")"/. {MUX_HOME}/; fi && '
                f"  chmod +x {MUX_HOME}/MuxSwarm; fi && "
                # task images are minimal: python3 for the stub is installed above
                f"cat > {MUX_HOME}/mcp_stub.py << 'MUXSTUBEOF'\n{MCP_STUB}\nMUXSTUBEOF\n"
                f"cat > {MUX_HOME}/validate_mux_run.py << 'MUXVALEOF'\n{RUN_VALIDATOR}\nMUXVALEOF\n"
                # mux writes Configs/Sessions/Context relative to its own
                # BaseDirectory, and run() executes as the agent user:
                f"chmod -R a+rwX {MUX_HOME} /tmp/mux-sandbox"
            ),
        )

    @override
    @with_prompt_template
    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        provider, model = self._split_model()
        endpoint = self._resolve_endpoint(provider)
        api_key = self._resolve_api_key(provider)

        # Regenerate both bench configs (idempotent; model can differ per trial).
        cfg = _bench_config(endpoint)
        swarm = _bench_swarm(model, self._agent)
        await self.exec_as_root(
            environment,
            command=(
                f"cat > {MUX_HOME}/BenchConfig.json << 'MUXEOF'\n{cfg}\nMUXEOF\n"
                f"cat > {MUX_HOME}/BenchSwarm.json << 'MUXEOF'\n{swarm}\nMUXEOF\n"
                f"chmod a+r {MUX_HOME}/BenchConfig.json {MUX_HOME}/BenchSwarm.json"
            ),
        )

        cli_flags = self.build_cli_flags()
        extra_flags = f"{cli_flags} " if cli_flags else ""

        # stdin from /dev/null: headless one-shot must never block on input.
        # The synced NDJSON log is also the authoritative completion contract.
        await self.exec_as_agent(
            environment,
            command=_mux_run_command(instruction, self._agent, extra_flags),
            env={
                "MUX_BENCH_API_KEY": api_key,
                # Minimal task images often lack libicu; without it .NET
                # FailFasts at startup (exit 134/SIGABRT). Invariant mode
                # removes the dependency entirely.
                "DOTNET_SYSTEM_GLOBALIZATION_INVARIANT": "1",
            },
        )

    # Matches mux's end-of-run cumulative usage line, e.g.
    #   {"type":"debug","message":"Total Tokens: 17,955 - Cached Tokens: 17,712"}
    _USAGE_RE = re.compile(r"Total Tokens: ([\d,]+) - Cached Tokens: ([\d,]+)")

    @override
    def populate_context_post_run(self, context: AgentContext) -> None:
        """Backfill token usage for the Harbor viewer/results from the synced
        NDJSON log. Mux's stdio path emits one cumulative usage line per turn;
        the LAST one is the session total. Semantics: 'Total' is the provider's
        session-cumulative TotalTokenCount snapshot (input+output, incl cache);
        output tokens are not separately emitted on the stdio path, so
        n_output_tokens stays None and the raw split lives in metadata."""
        try:
            logs = sorted(self.logs_dir.rglob("mux-ndjson.log"))
            if not logs:
                return
            text = logs[-1].read_text(errors="replace")
            matches = self._USAGE_RE.findall(text)
            if not matches:
                return
            total = max(int(m[0].replace(",", "")) for m in matches)
            cached = max(int(m[1].replace(",", "")) for m in matches)
            context.n_input_tokens = total
            context.n_cache_tokens = cached
            context.metadata = (context.metadata or {}) | {
                "mux_total_tokens_note": (
                    "n_input_tokens = mux session-cumulative TotalTokenCount "
                    "(input+output incl cache); output not separately emitted"
                ),
                "mux_usage_checkpoints": len(matches),
                "mux_final_usage_line": (
                    f"Total Tokens: {matches[-1][0]} - Cached Tokens: {matches[-1][1]}"
                ),
            }
        except Exception:
            pass  # usage backfill is best-effort; never fail the trial for it
