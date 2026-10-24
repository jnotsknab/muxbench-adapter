# MuxBench Adapter

Run [Mux-Swarm](https://github.com/jnotsknab/mux-swarm) on any [Harbor](https://docs.harborframework.com/) benchmark (Terminal-Bench, SWE-bench-style, your own tasks). One adapter, no per-benchmark code: it reads the working directory, package manager and task settings from the container itself.

## Quick start

```bash
# 1. Install Harbor (0.24.x or 0.18.x) and Docker
uv tool install harbor

# 2. Put the adapter on the Python path
git clone https://github.com/jnotsknab/muxbench-adapter muxbench
export PYTHONPATH="$PWD:$PYTHONPATH"

# 3. Run one task
harbor run -d terminal-bench/terminal-bench-2-1 -l 1 \
  --agent muxbench.mux_swarm:MuxSwarmAgent \
  -m anthropic/claude-opus-5-5 \
  --ae MUX_BENCH_API_KEY="$ANTHROPIC_API_KEY"
```

Results land in `./jobs/<timestamp>/`. Not sure what to run? See [which benchmarks to target](docs/BENCHMARKS.md).

## Go deeper

| I want to... | Read |
|---|---|
| set it up, use a proxy, read results, fix an error | [Usage guide](docs/USAGE.md) |
| understand what happens inside a trial | [How it works](docs/HOW_IT_WORKS.md) |
| pick benchmarks and a baseline | [Benchmark guide](docs/BENCHMARKS.md) |
| server sizing for big runs | [Benchmark server setup](BENCHMARK_SERVER_SETUP.md) |
| keep disk usage flat on long runs | [Disk guard](docs/USAGE.md#keep-disk-usage-flat-disk-guard) |
| run with the agent offline except the model (SWE-bench Pro V2) | [Locked network](docs/USAGE.md#locked-network-swe-bench-pro-v2-protocol) |
| write or change a Harbor agent | [Harbor custom agents](https://docs.harborframework.com/agents/custom-agents) |

## Options (`--ak key=value`)

| Option | Default | What it does |
|---|---|---|
| `endpoint` | provider map | OpenAI-compatible base URL for the model |
| `workdir` | container's working dir | Where Mux works (`/app`, `/testbed`, ...) |
| `mux_version` | `v0.16.0-nightly.20261023` | Mux release to install; checksum read from that release |
| `mux_url` + `mux_sha256` | none | Install from your own mirror (both required) |
| `agent` | `CodeAgent` | Which Mux agent runs the task |
| `sub` / `psub` | off | Let the agent delegate to sub-agents (sequential / parallel) |
| `prompt_template_path` | bundled | Your own prompt template, or `none` to send the task as-is |
| `effort` | `high` | Reasoning effort for every model role: `low`, `medium`, `high`, `xhigh`, `max` |

Secrets are passed with `--ae MUX_BENCH_API_KEY=...` and never written to job output.

## Compatibility

| | Status |
|---|---|
| Harbor 0.24.x, 0.18.x | verified |
| Linux x86_64 containers (glibc) | supported |
| Alpine / musl | supported: setup adds `gcompat`, `libstdc++`, `libgcc` with apk |
| arm64 | not supported until a Mux linux-arm64 build exists |
| Multi-step tasks | each step starts a fresh Mux session |

Last smoke test (2026-10-23): Terminal-Bench 2.1 `fix-git` and a SWE-style `/testbed` task both scored 1.0 on Harbor 0.24.0 and 0.18.0. Details in [How it works](docs/HOW_IT_WORKS.md#verification).

## Files

- `mux_swarm.py`: the Harbor agent (`MuxSwarmAgent`)
- `prompt_template.j2`: task prompt wrapper (deadline and verification guidance)
- `run_muxbench.sh` + `.env.example`: launcher that keeps secrets outside the repo
- `docs/`: guides linked above

This repo excludes job output, logs, caches, tarballs, credentials and `.bak.*` snapshots.
