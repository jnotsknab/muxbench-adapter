# How it works

What the adapter does for one trial, and why. For commands, see the [Usage guide](USAGE.md).

## The idea
Harbor gives an agent a running container and a text instruction, then runs the task's own tests. The adapter (`mux_swarm.py`, class `MuxSwarmAgent`) installs Mux in that container and runs it once, headless, with the instruction as its goal. Nothing in it is specific to one benchmark: everything task-specific is read from the container at run time.

```
Harbor                          container (task image)
  |-- setup ----------------------> install Mux (checksum-verified)
  |-- run(instruction) -----------> MuxSwarm --stdio --goal "<instruction>"
  |                                   |  works in the task's WORKDIR
  |<-- /logs/agent (synced) ---------+  mux-ndjson.log -> trajectory.json
  |-- verifier (task's tests) ----> reward
```

## Lifecycle of a trial
1. **Preflight.** Checks the container is x86_64. On Alpine/musl images it installs `gcompat` (a glibc compatibility layer) plus `libstdc++` and `libgcc`, because the Mux build targets glibc.
2. **Install tools.** Installs only what is missing (curl, tar, gzip, python3, pip, git, uv) with whichever package manager exists: apt-get, apk, dnf or yum.
3. **Install Mux.** Downloads the pinned release tarball (or your `mux_url`), verifies its SHA-256, unpacks it to `/installed-agent/mux`.
4. **Find the workdir.** Uses `--ak workdir` if given, else the container's own working directory (`pwd`). Terminal-Bench gives `/app`, SWE-bench-style images `/testbed`.
5. **Write the bench configs.** `BenchConfig.json` (one model provider, native file/shell tools, only the workdir and `/tmp` as allowed paths, any MCP servers the task declares) and `BenchSwarm.json` (the agent, the model, the reasoning effort, execution limits). Both are regenerated per trial. No BRAIN/MEMORY context is injected, and Mux's own `Context` folder is emptied at install, so the agent starts with no Mux docs or memory.
6. **Render the prompt.** `prompt_template.j2` wraps the task text with deadline and verification guidance. The deadline comes from the task's real agent timeout.
7. **Run Mux.** One headless process with stdin closed. Its event stream goes to `/logs/agent/mux-ndjson.log`. While it runs, the adapter follows that log and keeps `trajectory.json` current for the Harbor viewer.
8. **Validate.** A small script checks the run really happened (a turn started and finished, the provider returned tokens, no fatal API error). If not, the trial fails with exit 75 so it is counted as an infrastructure error, not a model failure.
9. **Grade.** Harbor runs the task's own tests. The adapter never sees the answer key.

## Design choices
- **Pinned engine, not "latest".** One run, one binary. Change it deliberately with `--ak mux_version`.
- **Discover, don't assume.** Workdir, package manager and MCP servers come from the container and the task, so a new dataset needs no new code.
- **Headless means no prompts.** Interactive confirmations would hang a container, so `--ultra` and `--giga` are not exposed, and the auto-continue limit is high so a turn never stops waiting for "continue".
- **Raw log is the source of truth.** The trajectory is a readable view built from it, and failures there never affect the reward.
- **Secrets stay out of artifacts.** The API key is passed as an environment variable for the run only.
- **Harbor versions.** Features are declared with Harbor's `capabilities` when available and fall back to the older flag on 0.18.

## Where to look in the code
| Topic | `mux_swarm.py` |
|---|---|
| options and checksum rules | `MuxSwarmAgent.__init__` |
| steps 1-3 | `install()` |
| step 4 | `_resolve_workdir()` |
| step 5 | `_bench_config()`, `_bench_swarm()`, `_task_mcp_servers()` |
| step 6 | `render_instruction()` |
| step 7 | `_mux_run_command()`, `run()` |
| step 8 | `RUN_VALIDATOR` |
| trajectory and usage | `_MuxTrajectoryBuilder`, `populate_context_post_run()` |

Harbor's side of the contract: [custom agents](https://docs.harborframework.com/agents/custom-agents) and the [Harbor repository](https://github.com/harbor-framework/harbor). Mux itself: [mux-swarm](https://github.com/jnotsknab/mux-swarm).

## Verification
Smoke tests on 2026-10-23 (Windows host, Docker Desktop, `claude-haiku-5-5` through a local OpenAI-compatible proxy):

| Task | Harbor | Workdir | Result |
|---|---|---|---|
| Terminal-Bench 2.1 `fix-git` | 0.24.0 | `/app/personal-site` | 1.0 |
| SWE-style task (git repo, hidden pytest) | 0.24.0 | `/testbed` | 1.0 |
| same SWE-style task | 0.18.0 | `/testbed` | 1.0 |
| Alpine 3.20 task (with gcompat) | 0.24.0 | `/work` | 1.0 |

These are plumbing checks (one task each), not benchmark scores.

## Known limits
- Token usage comes from Mux's telemetry file (per model call). With engines older than `v0.16.0-nightly.20261023` those numbers are under-counted; the adapter then falls back to the headless usage line.
- Each step of a multi-step task starts a fresh Mux session.
- Linux x86_64 only. Alpine/musl works through gcompat, not a native musl build.
