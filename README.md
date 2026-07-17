# MuxBench Adapter

Reproducible Harbor installed-agent adapter for benchmarking Mux-Swarm on Terminal-Bench.

## Contents

- `mux_swarm.py` — Harbor `MuxSwarmAgent` adapter.
- `prompt_template.j2` — benchmark operating guidance.
- `__init__.py` — package marker.

## Active benchmark behavior

The adapter snapshot currently:

- runs Mux-Swarm headlessly via `--stdio --goal`;
- pins the engine artifact to `v0.12.3-alpha` rather than `releases/latest`;
- tries a Tailscale tarball mirror first, falls back to the pinned GitHub release, and SHA-256 verifies the artifact before extraction;
- uses a high `maxAutoContinuesPerTurn` limit to prevent headless tasks from stopping on an interactive `continue` prompt;
- injects an optimized task prompt that verifies the on-disk artifact using the grader's mechanics, not design intent.

## Required runtime configuration

Do not commit secrets. Supply these at run time:

```bash
export MUX_BENCH_API_KEY='...'
export MUX_BENCH_ENDPOINT='http://host:port/v1'
```

Example run shape:

```bash
PYTHONPATH=/path/to/adapter \
harbor run -d terminal-bench/terminal-bench-2-1 \
  --agent 'muxbench.mux_swarm:MuxSwarmAgent' \
  -m anthropic/claude-opus-4-8 \
  --ak endpoint="$MUX_BENCH_ENDPOINT" \
  --ae MUX_BENCH_API_KEY="$MUX_BENCH_API_KEY" \
  -n 3 -r 0 --override-cpus 2 --override-memory-mb 6144 -k 5
```

## Repository policy

This repository intentionally excludes benchmark jobs, logs, caches, tarballs, local environment files, credentials, and historical `.bak.*` snapshots. The active source files are the reproducible adapter snapshot.
