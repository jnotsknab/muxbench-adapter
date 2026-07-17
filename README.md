# MuxBench Adapter

Reproducible Harbor installed-agent adapter for benchmarking Mux-Swarm on Terminal-Bench.

## Contents

- `mux_swarm.py` — Harbor `MuxSwarmAgent` adapter.
- `prompt_template.j2` — benchmark operating guidance.
- `__init__.py` — package marker.
- `run_muxbench.sh` — portable, secret-free Linux launcher.
- `.env.example` — placeholder-only protected runtime environment template.
- `BENCHMARK_SERVER_SETUP.md` — provider shortlist and Ubuntu bare-metal setup guide.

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

## Quick launch

Use the tracked launcher from a **local Linux clone**. Keep the real environment file outside Git:

```bash
install -d -m 700 ~/.config/muxbench
cp .env.example ~/.config/muxbench/env
chmod 600 ~/.config/muxbench/env
# Edit ~/.config/muxbench/env with the actual key and endpoint.

# Nine tasks, one attempt each.
MUXBENCH_VENV=~/bench/venv MUXBENCH_K=1 ./run_muxbench.sh --n-tasks 9

# Nine tasks, five attempts each (45 trials).
MUXBENCH_VENV=~/bench/venv ./run_muxbench.sh --n-tasks 9
```

See [`BENCHMARK_SERVER_SETUP.md`](BENCHMARK_SERVER_SETUP.md) for server sizing, provider shortlist, Docker setup, and operational guidance.

## Repository policy

This repository intentionally excludes benchmark jobs, logs, caches, tarballs, local environment files, credentials, and historical `.bak.*` snapshots. The active source files are the reproducible adapter snapshot.
