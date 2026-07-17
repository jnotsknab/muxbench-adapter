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

import asyncio
import contextlib
import json
import os
import re
import shlex
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
try:
    import tomllib  # py3.11+ (Harbor venv is 3.13)
except Exception:  # pragma: no cover
    tomllib = None
from typing import Any, override

from harbor.agents.installed.base import BaseInstalledAgent, CliFlag
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from harbor.models.trajectories import (
    Agent,
    FinalMetrics,
    Observation,
    ObservationResult,
    Step,
    ToolCall,
    Trajectory,
)
from harbor.utils.trajectory_utils import format_trajectory_json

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

# ATIF trajectory support ----------------------------------------------------
#
# Harbor's Trajectory pane (the same pane shown for the official Claude Code
# adapter) reads /logs/agent/trajectory.json while a trial is in progress and
# polls it. Mux already emits a complete structured event stream on --stdio;
# this adapter turns that stream into ATIF snapshots without changing the Mux
# command, its stdin/stdout contract, or the raw mux-ndjson.log used by the
# validator. The raw log remains the forensic source of truth; the ATIF file is
# a clean, viewer-oriented representation of prose plus expandable tool calls.
MUX_TRAJECTORY_NAME = "trajectory.json"
# The raw NDJSON log preserves every byte. The trajectory is intentionally
# bounded so a verbose command cannot make repeated live snapshots compete with
# the agent for disk/CPU on deadline-sensitive benchmark tasks.
MUX_TRAJECTORY_RESULT_LIMIT = 12_000
MUX_TRAJECTORY_SNAPSHOT_INTERVAL_SECONDS = 0.75


def _trajectory_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def _trajectory_tool_name(name: str) -> str:
    """Map internal Mux tool ids to concise Harbor trajectory labels."""
    names = {
        "execute_command_async": "Bash",
        "repl_shell_exec": "Python",
        "wait_job_progress": "Wait",
        "wait_python_progress": "Wait",
        "check_job_status": "Job status",
        "check_python_status": "Python status",
        "install_package_async": "Install package",
        "send_command_input": "Process input",
        "send_python_input": "Python input",
        "Filesystem_read_text_file": "Read file",
        "Filesystem_write_file": "Write file",
        "Filesystem_edit_file": "Edit file",
        "Filesystem_list_directory": "List directory",
        "Filesystem_create_directory": "Create directory",
        "Filesystem_move_file": "Move file",
        "analyze_image": "Analyze image",
        "list_skills": "List skills",
        "read_skill": "Read skill",
    }
    return names.get(name, name.replace("_", " ").strip() or "Tool")


def _trajectory_tool_arguments(tool: str, result: str) -> dict[str, Any]:
    """Recover the human-useful invocation detail carried by Mux tool results."""
    arguments: dict[str, Any] = {}
    job_match = re.search(r"Job ID:\s*([^\n\r]+)", result)
    if job_match:
        arguments["job_id"] = job_match.group(1).strip()
    if tool == "execute_command_async":
        match = re.search(r"(?:^|\n)Command:\s*(.*?)(?:\n\n|\nUse |$)", result, re.S)
        if match:
            arguments["command"] = match.group(1).strip()
    if tool in {"wait_python_progress", "check_python_status", "send_python_input"}:
        arguments["worker"] = "python"
    return arguments


def _clean_trajectory_result(result: Any) -> str:
    """Keep the trajectory readable; raw NDJSON always retains full output."""
    text = "" if result is None else str(result).replace("\x00", "")
    if len(text) <= MUX_TRAJECTORY_RESULT_LIMIT:
        return text
    omitted = len(text) - MUX_TRAJECTORY_RESULT_LIMIT
    return (
        text[:MUX_TRAJECTORY_RESULT_LIMIT]
        + f"\n\n[trajectory view truncated {omitted:,} characters; "
        "see mux-ndjson.log for the complete raw event]"
    )


def _format_trajectory_tool_result(tool: str, result: Any) -> str:
    """Make common Mux tool results as scannable as Claude's ATIF output."""
    text = _clean_trajectory_result(result)
    if tool == "execute_command_async":
        arguments = _trajectory_tool_arguments(tool, text)
        status = re.search(r"(?:^|\n)Status:\s*([^\n\r]+)", text)
        parts = []
        if job_id := arguments.get("job_id"):
            parts.append(f"[job_id] {job_id}")
        if status:
            parts.append(f"[status] {status.group(1).strip()}")
        if command := arguments.get("command"):
            parts.append(f"[command]\n{command}")
        return "\n\n".join(parts) if parts else text
    if tool in {"wait_job_progress", "check_job_status", "wait_python_progress", "check_python_status"}:
        arguments = _trajectory_tool_arguments(tool, text)
        status = re.search(r"(?:^|\n)Status:\s*([^\n\r]+)", text)
        stdout = re.search(r"--- STDOUT(?: \(new\))? ---\n(.*?)(?=\n--- STDERR|$)", text, re.S)
        stderr = re.search(r"--- STDERR(?: \(new\))? ---\n(.*)$", text, re.S)
        parts = []
        if job_id := arguments.get("job_id"):
            parts.append(f"[job_id] {job_id}")
        if status:
            parts.append(f"[status] {status.group(1).strip()}")
        if stdout and stdout.group(1).strip():
            parts.append(f"[stdout]\n{stdout.group(1).strip()}")
        if stderr and stderr.group(1).strip():
            parts.append(f"[stderr]\n{stderr.group(1).strip()}")
        return "\n\n".join(parts) if parts else text
    return text


class _MuxTrajectoryBuilder:
    """Incrementally convert Mux stdio NDJSON into Harbor's ATIF format.

    The viewer renders one ATIF agent step as clean Markdown prose followed by
    expandable tool blocks, exactly the primitive used by Claude Code's Harbor
    adapter. Mux emits tool *results* rather than a separate call event on some
    paths, so a result synthesizes its corresponding ATIF ToolCall.
    """

    def __init__(self, instruction: str, model_name: str, agent_version: str):
        self._model_name = model_name
        self._agent_version = agent_version
        self._steps: list[Step] = [
            Step(
                step_id=1,
                timestamp=_trajectory_timestamp(),
                source="user",
                message=instruction,
            )
        ]
        self._next_step_id = 2
        self._stream_step: Step | None = None
        self._last_agent_step: Step | None = None
        self._last_step_had_tool = False
        self._pending_stream_after_tool = False
        self._event_index = 0
        self._total_tokens: int | None = None
        self._cached_tokens: int | None = None

    def _add_agent_step(self, message: str = "", *, llm_call_count: int = 1) -> Step:
        step = Step(
            step_id=self._next_step_id,
            timestamp=_trajectory_timestamp(),
            source="agent",
            model_name=self._model_name,
            message=message,
            llm_call_count=llm_call_count,
        )
        self._next_step_id += 1
        self._steps.append(step)
        self._last_agent_step = step
        self._last_step_had_tool = False
        return step

    def _add_system_step(self, message: str) -> None:
        if not message:
            return
        self._steps.append(
            Step(
                step_id=self._next_step_id,
                timestamp=_trajectory_timestamp(),
                source="system",
                message=message,
            )
        )
        self._next_step_id += 1

    def consume_line(self, raw_line: str) -> bool:
        try:
            event = json.loads(raw_line)
        except (TypeError, json.JSONDecodeError):
            return False
        if not isinstance(event, dict):
            return False
        self.consume_event(event)
        return True

    def consume_event(self, event: dict[str, Any]) -> None:
        self._event_index += 1
        event_type = str(event.get("type", ""))

        if event_type == "stream":
            text = event.get("text")
            if not isinstance(text, str) or not text:
                return
            if self._stream_step is None:
                # A new prose message after a tool result is a new model turn;
                # never append it to the prior turn's already-rendered tool card.
                if self._pending_stream_after_tool:
                    self._stream_step = self._add_agent_step()
                    self._pending_stream_after_tool = False
                elif self._last_agent_step is None:
                    self._stream_step = self._add_agent_step()
                else:
                    self._stream_step = self._last_agent_step
            self._stream_step.message = str(self._stream_step.message) + text
            return

        if event_type == "stream_end":
            self._stream_step = None
            return

        if event_type in {"tool_result", "function_result"}:
            tool = str(event.get("tool") or "Tool")
            # Attach a tool result to immediately preceding prose. Consecutive
            # result-only events form discrete deterministic steps, preventing a
            # giant unrelated tool pile in the viewer.
            if self._last_agent_step is None or self._last_step_had_tool:
                target = self._add_agent_step(llm_call_count=0)
            else:
                target = self._last_agent_step
            raw_result = event.get("result", event.get("output", event.get("content", "")))
            result = _format_trajectory_tool_result(tool, raw_result)
            call_id = f"mux-{self._event_index}"
            call = ToolCall(
                tool_call_id=call_id,
                function_name=_trajectory_tool_name(tool),
                arguments=_trajectory_tool_arguments(tool, result),
                extra={"mux_tool": tool},
            )
            target.tool_calls = [*(target.tool_calls or []), call]
            prior_results = list(target.observation.results) if target.observation else []
            prior_results.append(ObservationResult(source_call_id=call_id, content=result))
            target.observation = Observation(results=prior_results)
            self._last_step_had_tool = True
            self._pending_stream_after_tool = True
            self._stream_step = None
            return

        if event_type == "error":
            self._add_system_step(f"**Mux error**\n\n{event.get('message', 'Unknown error')}")
            return

        if event_type == "debug":
            message = str(event.get("message", ""))
            match = re.search(r"Total Tokens: ([\d,]+) - Cached Tokens: ([\d,]+)", message)
            if match:
                self._total_tokens = int(match.group(1).replace(",", ""))
                self._cached_tokens = int(match.group(2).replace(",", ""))
            return

        if event_type == "agent_turn_end":
            self._stream_step = None

    def trajectory(self) -> Trajectory:
        return Trajectory(
            schema_version="ATIF-v1.7",
            session_id="mux-stdio",
            agent=Agent(
                name="mux-swarm",
                version=self._agent_version,
                model_name=self._model_name,
                extra={"event_source": "mux-ndjson.log"},
            ),
            steps=self._steps,
            final_metrics=FinalMetrics(
                total_prompt_tokens=self._total_tokens,
                total_cached_tokens=self._cached_tokens,
                total_steps=len(self._steps),
                extra={
                    "token_accounting": (
                        "Mux total is session-cumulative provider token usage; "
                        "output tokens are not emitted separately on stdio."
                    )
                },
            ),
        )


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

    # Causes Harbor to discover, serve, and upload agent/trajectory.json as an
    # ATIF trajectory—the same presentation path used by its Claude Code adapter.
    SUPPORTS_ATIF: bool = True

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
        return MUX_RELEASE_TAG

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
    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        # Preserve the original task as the first ATIF user step. The Mux process
        # receives the same rendered prompt it did under @with_prompt_template;
        # only trajectory presentation uses the unadorned task text.
        raw_instruction = instruction
        instruction = self.render_instruction(instruction)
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

        # /logs/agent is mounted by Harbor. Follow Mux's existing line-oriented
        # stdio log from the host side and atomically refresh trajectory.json so
        # Harbor Viewer can render prose + expandable tool blocks while the trial
        # is running. This observer never consumes or pipes Mux stdout.
        builder = _MuxTrajectoryBuilder(raw_instruction, model, self.version() or MUX_RELEASE_TAG)
        self._mux_trajectory_instruction = raw_instruction
        self._mux_trajectory_builder = builder
        self._write_trajectory_snapshot(builder)
        stop_snapshots = asyncio.Event()
        snapshotter = asyncio.create_task(
            self._follow_mux_trajectory(self.logs_dir / "mux-ndjson.log", builder, stop_snapshots)
        )

        cli_flags = self.build_cli_flags()
        extra_flags = f"{cli_flags} " if cli_flags else ""
        try:
            # stdin from /dev/null: headless one-shot must never block on input.
            # The synced NDJSON log remains the authoritative completion contract.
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
        finally:
            stop_snapshots.set()
            # Do not mask a Harbor timeout/cancellation with presentation work.
            # A final post-run replay below recovers any last line if cancellation
            # prevents this best-effort join from finishing.
            try:
                await asyncio.shield(snapshotter)
            except asyncio.CancelledError:
                snapshotter.cancel()
                raise
            except Exception:
                snapshotter.cancel()
                with contextlib.suppress(Exception):
                    await snapshotter
            self._write_trajectory_snapshot(builder)

    # Matches mux's end-of-run cumulative usage line, e.g.
    #   {"type":"debug","message":"Total Tokens: 17,955 - Cached Tokens: 17,712"}
    _USAGE_RE = re.compile(r"Total Tokens: ([\d,]+) - Cached Tokens: ([\d,]+)")

    def _write_trajectory_snapshot(self, builder: _MuxTrajectoryBuilder) -> None:
        """Atomically expose an ATIF snapshot to Harbor Viewer; never raise."""
        try:
            self.logs_dir.mkdir(parents=True, exist_ok=True)
            path = self.logs_dir / MUX_TRAJECTORY_NAME
            temporary = path.with_suffix(path.suffix + ".tmp")
            temporary.write_text(format_trajectory_json(builder.trajectory().to_json_dict()), encoding="utf-8")
            temporary.replace(path)
        except Exception:
            pass  # presentation must never affect a benchmark reward

    async def _follow_mux_trajectory(
        self,
        log_path: Path,
        builder: _MuxTrajectoryBuilder,
        stop: asyncio.Event,
    ) -> None:
        """Tail the mounted NDJSON log into bounded, loss-tolerant ATIF snapshots."""
        offset = 0
        pending = b""
        last_snapshot_at = 0.0
        while True:
            changed = False
            try:
                if log_path.exists():
                    # Keep offsets in bytes. TextIO's buffered-cookie offsets can
                    # skip append-only bytes after a partial UTF-8/JSON line when
                    # the log is on a mounted volume.
                    with log_path.open("rb") as handle:
                        handle.seek(offset)
                        pending += handle.read()
                        offset = handle.tell()
                    # A writer can be observed halfway through a JSON line. Retain
                    # that byte suffix for the next poll rather than discarding it.
                    complete, separator, pending_suffix = pending.rpartition(b"\n")
                    if separator:
                        for raw_line in complete.splitlines():
                            changed = builder.consume_line(raw_line.decode("utf-8", errors="replace")) or changed
                        pending = pending_suffix
                if changed and monotonic() - last_snapshot_at >= MUX_TRAJECTORY_SNAPSHOT_INTERVAL_SECONDS:
                    self._write_trajectory_snapshot(builder)
                    last_snapshot_at = monotonic()
            except Exception:
                # A transient mounted-file race is safe to ignore; later polls or
                # the post-run replay will recover every raw event.
                pass

            if stop.is_set():
                # One final read has already happened in this iteration. Exit
                # immediately so trajectory presentation adds no measurable delay
                # to a completed or cancelled benchmark trial; post-run replay
                # still reconstructs the complete immutable log.
                return
            await asyncio.sleep(0.20)

    def _replay_mux_trajectory(self, log_path: Path) -> _MuxTrajectoryBuilder:
        builder = _MuxTrajectoryBuilder(
            getattr(self, "_mux_trajectory_instruction", ""),
            self._split_model()[1],
            self.version() or MUX_RELEASE_TAG,
        )
        try:
            with log_path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    builder.consume_line(line)
        except Exception:
            pass
        return builder

    @override
    def populate_context_post_run(self, context: AgentContext) -> None:
        """Finalize the clean Harbor ATIF trajectory and backfill Mux usage."""
        try:
            logs = sorted(self.logs_dir.rglob("mux-ndjson.log"))
            if not logs:
                return
            log_path = logs[-1]
            # Keep timestamps captured during the live run: Harbor uses them for
            # the clean relative-duration labels in Trajectory view. The follower
            # performs one final read after stop is requested, so a normal run's
            # builder is complete. Replay only after an unusual path where no live
            # observer was created (for example, post-hoc log collection).
            builder = getattr(self, "_mux_trajectory_builder", None)
            if not isinstance(builder, _MuxTrajectoryBuilder):
                builder = self._replay_mux_trajectory(log_path)
            self._write_trajectory_snapshot(builder)

            text = log_path.read_text(errors="replace")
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
                "mux_trajectory": "agent/trajectory.json (ATIF-v1.7)",
            }
        except Exception:
            pass  # trajectory/usage presentation must never fail a trial
