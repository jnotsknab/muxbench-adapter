#!/usr/bin/env bash
# Portable, secret-free launcher for Mux-Swarm Harbor runs (default dataset: Terminal-Bench 2.1).
#
# Run from a LOCAL Linux clone of this repository, not a network mount:
#   cp .env.example ~/.config/muxbench/env   # then fill in local values
#   MUXBENCH_K=1 ./run_muxbench.sh --n-tasks 9
#
# The protected env file must contain:
#   MUX_BENCH_API_KEY=...
#   MUX_BENCH_ENDPOINT=http://your-mux-proxy:8319/v1
# It is deliberately outside this repository and must be mode 600.

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BENCH_ROOT="${MUXBENCH_ROOT:-$SCRIPT_DIR}"
VENV="${MUXBENCH_VENV:-$BENCH_ROOT/venv}"
JOBS="${MUXBENCH_JOBS_DIR:-$HOME/jobs}"
ENV_FILE="${MUXBENCH_ENV_FILE:-$HOME/.config/muxbench/env}"

if [[ ! -x "$VENV/bin/harbor" ]]; then
  echo "Missing Harbor executable: $VENV/bin/harbor" >&2
  echo "Set MUXBENCH_VENV to your Harbor virtual environment, or create it first." >&2
  exit 2
fi
if [[ ! -r "$ENV_FILE" ]]; then
  echo "Missing protected environment file: $ENV_FILE" >&2
  echo "Create it with mode 600; see .env.example." >&2
  exit 2
fi

set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a

: "${MUX_BENCH_API_KEY:?MUX_BENCH_API_KEY missing from $ENV_FILE}"
: "${MUX_BENCH_ENDPOINT:?MUX_BENCH_ENDPOINT missing from $ENV_FILE}"

# These defaults preserve the desktop baseline. Override deliberately, e.g.:
# MUXBENCH_K=1 MUXBENCH_CONCURRENCY=3 ./run_muxbench.sh --n-tasks 9
K="${MUXBENCH_K:-5}"
N="${MUXBENCH_CONCURRENCY:-3}"
CPUS="${MUXBENCH_CPUS_PER_TRIAL:-2}"
MEM_MB="${MUXBENCH_MEMORY_MB:-6144}"
MODEL="${MUXBENCH_MODEL:-anthropic/claude-opus-4-8}"
DATASET="${MUXBENCH_DATASET:-terminal-bench/terminal-bench-2-1}"
AGENT="${MUXBENCH_AGENT:-muxbench.mux_swarm:MuxSwarmAgent}"

export TMPDIR="${MUXBENCH_TMPDIR:-$BENCH_ROOT/tmp}"
export PYTHONPATH="$SCRIPT_DIR${PYTHONPATH:+:$PYTHONPATH}"
mkdir -p "$TMPDIR" "$JOBS"

# Prevent accidental use of a stale/missing adapter before Harbor starts work.
"$VENV/bin/python3" -c 'import muxbench.mux_swarm' \
  || { echo "Cannot import muxbench.mux_swarm from $SCRIPT_DIR" >&2; exit 2; }

cat <<EOF
Mux Harbor launch configuration:
  dataset: $DATASET
  model: $MODEL
  endpoint: $MUX_BENCH_ENDPOINT
  API key: MUX_BENCH_API_KEY (redacted)
  k=$K  concurrency=$N  per-trial cpu=$CPUS  mem=${MEM_MB}MB
  jobs: $JOBS
EOF

exec "$VENV/bin/harbor" run \
  -d "$DATASET" \
  -o "$JOBS" \
  --agent "$AGENT" \
  -m "$MODEL" \
  --ak "endpoint=$MUX_BENCH_ENDPOINT" \
  --ae "MUX_BENCH_API_KEY=$MUX_BENCH_API_KEY" \
  -n "$N" -r 0 \
  --override-cpus "$CPUS" \
  --override-memory-mb "$MEM_MB" \
  -k "$K" \
  "$@"
