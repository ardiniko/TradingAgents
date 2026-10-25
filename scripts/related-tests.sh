#!/usr/bin/env bash
# Factory fast check: run the tests related to one edited file.
# A test file runs itself; a source file runs the tests that import or name its
# module (capped at 25 files). No related tests is a pass.
set -uo pipefail
f="${1:?usage: related-tests.sh FILE}"
pytest_q=(uv run --quiet pytest -q -x --no-header -p no:cacheprovider)

case "$f" in
  tests/*test_*.py) exec "${pytest_q[@]}" "$f" ;;
  *.py) ;;
  *) exit 0 ;;
esac

mod="${f%.py}"
mod="${mod//\//.}"
mod="${mod%.__init__}"
name="${mod##*.}"
mapfile -t tests < <(grep -rlE "${mod//./\\.}|\\b${name}\\b" tests --include='test_*.py' 2>/dev/null | head -25)
((${#tests[@]})) || exit 0

"${pytest_q[@]}" "${tests[@]}"
rc=$?
((rc == 5)) && exit 0 # nothing collected
exit "$rc"
