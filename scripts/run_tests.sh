#!/usr/bin/env bash
# Run the AbletonMCP test suite with the repo's .venv and save a report.
#
#   scripts/run_tests.sh                 unit tests (no Live needed)
#   scripts/run_tests.sh --integration   integration tests (needs Live running with the Remote Script)
#   scripts/run_tests.sh -k device_path  any extra args are passed to pytest
#
# Reports go to test_reports/<timestamp>/ (summary.txt, pytest.log, junit.xml);
# test_reports/latest points at the newest one. Exit code is pytest's.
set -u -o pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT" || exit 2
PY=".venv/bin/python"

MODE="unit"
EXTRA=()
for arg in "$@"; do
  case "$arg" in
    --integration) MODE="integration" ;;
    *) EXTRA+=("$arg") ;;
  esac
done

if [ ! -x "$PY" ]; then
  echo "No .venv found at $ROOT/.venv. Create it and install the project first (see README)." >&2
  exit 2
fi
if ! "$PY" -m pytest --version >/dev/null 2>&1; then
  echo "pytest is not installed in .venv. Install it with: $PY -m pip install pytest" >&2
  exit 2
fi

STAMP="$(date +%Y%m%d_%H%M%S)"
OUT="test_reports/$STAMP"
mkdir -p "$OUT"

BRANCH="$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
COMMIT="$(git rev-parse --short HEAD 2>/dev/null || echo unknown)"
DIRTY="$(git status --porcelain --untracked-files=no 2>/dev/null | wc -l | tr -d ' ')"

echo "== $MODE tests | branch $BRANCH @ $COMMIT | $DIRTY modified tracked files =="

SECONDS=0
if [ "$MODE" = "integration" ]; then
  "$PY" -m pytest tests/integration -m integration -q -ra --junitxml="$OUT/junit.xml" \
    ${EXTRA[@]+"${EXTRA[@]}"} 2>&1 | tee "$OUT/pytest.log"
else
  "$PY" -m pytest tests/unit -q -ra --junitxml="$OUT/junit.xml" \
    ${EXTRA[@]+"${EXTRA[@]}"} 2>&1 | tee "$OUT/pytest.log"
fi
RC=${PIPESTATUS[0]}
ELAPSED=$SECONDS

RESULT="$(grep -v '^[[:space:]]*$' "$OUT/pytest.log" | tail -n 1)"
{
  echo "date:      $(date '+%Y-%m-%d %H:%M:%S %Z')"
  echo "mode:      $MODE"
  echo "branch:    $BRANCH"
  echo "commit:    $COMMIT (modified tracked files: $DIRTY)"
  echo "python:    $("$PY" --version 2>&1)"
  echo "result:    $RESULT"
  echo "exit code: $RC"
  echo "wall time: ${ELAPSED}s"
} > "$OUT/summary.txt"

ln -sfn "$STAMP" test_reports/latest
echo
cat "$OUT/summary.txt"
echo "report:    $ROOT/$OUT"
exit "$RC"
