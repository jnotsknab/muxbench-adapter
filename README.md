# MuxBench Adapter

Reproducible Harbor installed-agent adapter for benchmarking Mux-Swarm on any Harbor dataset (Terminal-Bench, SWE-bench-style, local tasks).

## Contents

- `mux_swarm.py` — Harbor `MuxSwarmAgent` adapter.
- `prompt_template.j2` — benchmark operating guidance.
- `__init__.py` — package marker.
- `run_muxbench.sh` — portable, secret-free Linux launcher.
- `.env.example` — placeholder-only protected runtime environment template.
- `BENCHMARK_SERVER_SETUP.md` — provider shortlist and Ubuntu bare-metal setup guide.

## Active benchmark behavior

The adapter:

- runs Mux-Swarm headlessly via `--stdio --goal` in the task's own working directory (container cwd = task/image WORKDIR, e.g. `/app`, `/testbed`; override with `--ak workdir=/path`);
- pins the engine to `v0.16.0-nightly.20261022` (SHA-256 verified). Override with `--ak mux_version=<tag>` (checksum read from that release's `SHA256SUMS`) or `--ak mux_url=<url> --ak mux_sha256=<hex>` for a mirror;
- installs only missing tools (curl/tar/gzip/python3/pip/git, uv) with whichever package manager the image has: apt-get, apk, dnf or yum;
- wires task/job MCP servers (`[environment] mcp_servers` / `--mcp`) into Mux;
- emits an ATIF trajectory (`agent/trajectory.json`) live on mounted environments and from the downloaded log on remote ones;
- uses a high `maxAutoContinuesPerTurn` so headless turns never stop on an interactive `continue` prompt;
- injects `prompt_template.j2` (benchmark-neutral operating guidance + the task's real time budget). Opt out with `--ak prompt_template_path=none`.

## Compatibility

| | Status |
|---|---|
| Harbor 0.24.x | verified (capabilities API) |
| Harbor 0.18.x | verified (legacy `SUPPORTS_ATIF` path) |
| Containers | Linux x86_64 + glibc, root for install |
| Alpine / musl | unsupported: fails setup with a clear message (Mux ships a glibc build) |
| arm64 | unsupported until a linux-arm64 Mux build exists |
| Multi-step tasks | each step runs a fresh Mux session (no resume) |

Smoke test 2026-10-23 (Windows host, Docker Desktop, claude-haiku-5-5 via local CLIProxy): TB2 `fix-git` (workdir `/app/personal-site`) 1.0, SWE-style `/testbed` task 1.0 on Harbor 0.24.0 and 0.18.0, Alpine task rejected at setup.

## Models

`-m provider/model`: the provider picks the OpenAI-compatible endpoint (built-in map, then Harbor's own provider table), the bare model id goes into the bench Swarm.json. For a proxy, use `--ak endpoint=http://host:port/v1` and `--ae MUX_BENCH_API_KEY=...`. From Docker Desktop, a proxy on the host is `http://host.docker.internal:<port>/v1`.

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
