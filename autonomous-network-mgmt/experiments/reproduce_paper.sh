#!/usr/bin/env bash
set -euo pipefail
project_dir=$(cd "$(dirname "$0")/.." && pwd)
stack_options=()
if [[ ${PAPER_USE_RUNNING:-0} != 1 ]]; then
    stack_options+=(--start-stack)
fi
exec python3 "$project_dir/experiments/paper_experiment.py" "${stack_options[@]}" "$@"
