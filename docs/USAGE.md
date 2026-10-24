# Usage guide

How to run the adapter, point it at a model, read the results and fix common errors. For what happens inside a trial, see [How it works](HOW_IT_WORKS.md).

## Contents
- [Prerequisites](#prerequisites)
- [Run a benchmark](#run-a-benchmark)
- [Choose a model and endpoint](#choose-a-model-and-endpoint)
- [Pin or override the Mux version](#pin-or-override-the-mux-version)
- [Read the results](#read-the-results)
- [Choose a reasoning effort](#choose-a-reasoning-effort)
- [Keep disk usage flat (disk guard)](#keep-disk-usage-flat-disk-guard)
- [Locked network (SWE-bench Pro V2 protocol)](#locked-network-swe-bench-pro-v2-protocol)
- [Run on your own tasks](#run-on-your-own-tasks)
- [Troubleshooting](#troubleshooting)

## Prerequisites
- [Harbor](https://docs.harborframework.com/) 0.24.x or 0.18.x (`uv tool install harbor`) and Docker. See the [Harbor repo](https://github.com/harbor-framework/harbor) for cloud sandboxes (Modal, Daytona, ...).
- This repo's parent directory on `PYTHONPATH`, so Harbor can import `muxbench.mux_swarm` (see the [README quick start](../README.md#quick-start)).
- A model API key. It is passed as `--ae MUX_BENCH_API_KEY=...` and is not written to job output.

## Run a benchmark
General form:

```bash
harbor run -d <dataset> \
  --agent muxbench.mux_swarm:MuxSwarmAgent \
  -m <provider/model> \
  --ae MUX_BENCH_API_KEY="$KEY" \
  -l 3 -k 1 -n 3
```

`-l` limits the number of tasks, `-k` is attempts per task, `-n` is trials in parallel. Run `harbor run --help` for the rest. Start with `-l 1`, then a small pilot, then the full dataset. Which dataset to pick: [Benchmark guide](BENCHMARKS.md).

For repeatable long runs on a Linux box, use `run_muxbench.sh` with a protected env file (see `.env.example` and [BENCHMARK_SERVER_SETUP.md](../BENCHMARK_SERVER_SETUP.md)).

## Choose a model and endpoint
`-m provider/model`: the provider prefix selects the endpoint, the rest is the model id.

| Situation | What to pass |
|---|---|
| OpenAI, Anthropic, OpenRouter, xAI, DeepSeek, Mistral | just `-m` and `MUX_BENCH_API_KEY` |
| Any other provider Harbor knows | same; the adapter falls back to Harbor's provider table |
| A proxy or self-hosted server | `--ak endpoint=http://host:port/v1` |
| Proxy running on the Docker host (Docker Desktop) | `--ak endpoint=http://host.docker.internal:<port>/v1` |

Mux talks to an OpenAI-compatible API, so the endpoint must expose `/v1/chat/completions`.

## Pin or override the Mux version
The default is a fixed release (never "latest") so every trial in a run uses the same binary.

| Goal | Option |
|---|---|
| a different release | `--ak mux_version=v0.15.2-alpha` (checksum read from that release's `SHA256SUMS`) |
| your own mirror or build | `--ak mux_url=https://... --ak mux_sha256=<hex>` (both required) |

## Read the results
Each trial writes to `jobs/<job>/<task>__<id>/`:

| File | Contents |
|---|---|
| `result.json` | reward, exceptions, token counts |
| `agent/trajectory.json` | step-by-step trajectory for `harbor view` |
| `agent/mux-ndjson.log` | the raw Mux event stream (ground truth) |
| `verifier/` | the grader's output (`reward.txt`, test logs) |

```bash
harbor view jobs        # browse trials in the Harbor viewer
```

Token counts (input incl. cached, cached, output, per model) come from Mux's own telemetry (`agent/mux-telemetry.jsonl`, one record per model call) and need Mux `v0.16.0-nightly.20261023` or later. `cost_usd` is left empty on purpose: Mux's price table is approximate.

## Choose a reasoning effort
`--ak effort=<low|medium|high|xhigh|max>` sets the reasoning effort for every model role (default `high`). Match the setting of the numbers you compare against: Anthropic's published Claude results are usually at `max` (check the model's system card), while the Claude API defaults to `high` and Claude Code to `medium`. Higher effort means far more output tokens per task.

## Keep disk usage flat (disk guard)
Prebuilt task images (SWE-bench Pro: 5-15 GB each) stay on disk after a trial. Add the bundled job plugin to clean up after every trial:

```bash
harbor run ... --plugin muxbench.disk_guard:DiskGuard --pk min_free_gb=100 --pk max_drift_pct=25
```

After each trial it removes that trial's base image once no other trial in the job needs it (images that existed before the job are never touched), prunes stopped containers, dangling images, unused networks/volumes and old build cache, then measures free space and logs before/after to `<job>/disk_guard.jsonl`.

| Option | Default | What it does |
|---|---|---|
| `min_free_gb` | 30 | Stop the job if available space drops below this |
| `max_drift_pct` | 10 | Stop the job if available space falls this far below the start-of-job baseline |
| `warmup_trials` | 3 | Trials before the drift check starts |
| `abort` | true | `false` = log the trip only |
| `remove_task_images` | true | Remove each task's base image after its last trial |
| `build_cache_age` | 24h | Build cache older than this is pruned |

Running trials hold their images, so drift naturally rises with concurrency: give `max_drift_pct` headroom for `-n` × image size. A stopped job keeps its finished trials; resume with `harbor job resume -p <job_dir>`. It works with any agent, not only Mux.

## Locked network (SWE-bench Pro V2 protocol)
Some datasets require the agent phase to reach only the model endpoint ([SWE-bench Pro V2](https://github.com/scaleapi/SWE-bench_Pro-os/tree/main/v2): `[agent] network_mode = "no-network"` plus `--allow-agent-host <model host>`). Harbor's own Docker egress control needs nftables kernel features that Docker Desktop lacks, so use the bundled sandbox instead:

```bash
harbor run -p SWE-bench_Pro-os/v2/tasks \
  -e muxbench.locked_docker:LockedDocker \
  --ek relays=modelrelay:49317=host.docker.internal:49317 \
  --allow-agent-host modelrelay \
  --agent muxbench.mux_swarm:MuxSwarmAgent --ak endpoint=http://modelrelay:49317/v1 ...
```

During the agent phase the task container sits on a Docker `--internal` network (no route out, no external DNS); a relay container per allowed alias is the only path out. Setup and verifier phases stay public, as the protocol specifies. Each switch is logged to `agent/network_policy.jsonl`.

Then re-grade every captured diff on a pristine image with Scale's own tooling. The adapter writes `agent/model.patch` after each run:

```bash
PYTHONPATH=SWE-bench_Pro-os/v2/tooling harbor run -p SWE-bench_Pro-os/v2/tasks \
  -a patch_replay:PatchReplayAgent -m replay --ak source_job=jobs/<job> \
  -e muxbench.locked_docker:LockedDocker --ek relays=... --allow-agent-host modelrelay --job-name <job>-regrade
```

Verify the lock before a real run with Scale's network probe (`v2/tooling/probe/make_probe_task.py --kind net`, run with `-a oracle`): every host must report `http=000`. On Windows, clone the dataset with `core.autocrlf=false`; CRLF checkouts break the gold patches. Check against `v2/SHA256SUMS`.

## Run on your own tasks
A Harbor task is a folder with `task.toml`, `instruction.md`, `environment/Dockerfile`, `tests/test.sh`. Scaffold one with `harbor task init`, then:

```bash
harbor run -p path/to/task --agent muxbench.mux_swarm:MuxSwarmAgent -m <provider/model> --ae MUX_BENCH_API_KEY="$KEY"
```

The working directory is whatever the Dockerfile sets with `WORKDIR`. Harbor's own guide: [custom agents](https://docs.harborframework.com/agents/custom-agents) and [task format](https://docs.harborframework.com/).

## Troubleshooting
| Message or symptom | Cause and fix |
|---|---|
| `apk add gcompat libstdc++ libgcc failed` | Alpine image with no network or a broken package mirror during setup. Mux needs those three packages to run on musl. |
| `musl image without apk` | A musl image that is not Alpine. Install a glibc compatibility layer in the image, or use a glibc-based image. |
| `mux-swarm needs an x86_64 container` | arm64 image or host. Use an amd64 sandbox. |
| `--ak mux_url requires --ak mux_sha256` | Add the tarball's SHA-256. |
| `No API key: pass --ae MUX_BENCH_API_KEY=...` | Set the key, or export the provider's usual variable (e.g. `OPENAI_API_KEY`). |
| `Unknown provider ...: pass --ak endpoint=...` | Give the endpoint explicitly. |
| Trial ends with exit 75 and "Mux run validation failed" | Mux started but the provider failed (no turn, zero tokens, or fatal API error). Read the tail of `agent/mux-ndjson.log`. |
| Proxy returns 401 from inside the container | The key reached the container but the proxy rejected it; check the key and that the proxy listens on an address the container can reach. |
| `required file not found` / exit 127 when launching Mux | Older adapter on an Alpine image (no compatibility layer); update the adapter. |
