#!/usr/bin/env bash
# 네 조건 복귀 제어 실험을 새 출력 디렉터리에서 동결·실행한다.
# 사용: PYTHON=/home/dongsu/.local/share/vagus-research/venv/bin/python bash scripts/run_factorial_research.sh <dev|dev_base|dev_mid97|test> <새 출력 디렉터리>
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${PYTHON:-python3}"
export PYTHONUTF8=1

if [[ "${1:-}" == "--help" || "${1:-}" == "-h" ]]; then
  printf '사용법: PYTHON=<python> bash %s <dev|dev_base|dev_mid97|test> <새 출력 디렉터리>\n' "$0"
  exit 0
fi
if (( $# != 2 )); then
  printf '사용법: %s <dev|dev_base|dev_mid97|test> <새 출력 디렉터리>\n' "$0" >&2
  exit 2
fi

SPLIT="$1"
OUT="$2"
if [[ -e "$OUT" || -L "$OUT" ]]; then
  printf '출력 경로가 이미 존재합니다: %s\n' "$OUT" >&2
  exit 2
fi
mkdir -p "$(dirname "$OUT")"
mkdir "$OUT"
OUT="$(cd "$OUT" && pwd)"
cd "$ROOT/experiments"

printf '네 조건 회귀·계약 테스트를 실행합니다.\n'
"$PY" -m recovery_factorial.test_factorial

printf '네 조건 프로토콜·소스·시나리오를 동결합니다: %s\n' "$OUT"
"$PY" -m recovery_factorial.runner freeze --output-dir "$OUT"

printf '네 조건 %s 평가를 실행합니다.\n' "$SPLIT"
"$PY" -m recovery_factorial.runner run --manifest "$OUT/manifest.json" --split "$SPLIT"

printf '네 조건 한국어 요약 보고서를 생성합니다.\n'
"$PY" -m recovery_factorial.runner report --input "$OUT/$SPLIT.json" --output "$OUT/REPORT_$SPLIT.md"

printf '네 조건 실험 완료: %s\n' "$OUT"
