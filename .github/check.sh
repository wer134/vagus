#!/usr/bin/env bash
set -euo pipefail
for file in .githooks/* .github/test-hooks.sh; do
  sh -n "$file"
done
sh .github/test-hooks.sh
cd autonomous-network-mgmt
ruff check --config ../ruff-research.toml experiments/recovery_* scripts/research_*.py scripts/test_research_reporting.py
python -m compileall -q experiments/recovery_* scripts
cd experiments
for file in recovery_*/test_*.py; do
  module=${file%.py}
  python -m "${module//\//.}"
done
python ../scripts/test_research_reporting.py
