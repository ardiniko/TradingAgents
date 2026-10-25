#!/usr/bin/env bash
# Factory fast check: ruff on one edited file, Python files only.
#   ruff-file.sh imports FILE   sort imports (upstream defers `ruff format`, so we never reformat)
#   ruff-file.sh lint FILE      lint with safe fixes
set -uo pipefail
mode="${1:?usage: ruff-file.sh imports|lint FILE}"
f="${2:?usage: ruff-file.sh imports|lint FILE}"
[[ "$f" == *.py ]] || exit 0
case "$mode" in
  imports) exec uv run --quiet ruff check --select I --fix --quiet "$f" ;;
  lint) exec uv run --quiet ruff check --fix --quiet "$f" ;;
  *) echo "unknown mode: $mode" >&2; exit 2 ;;
esac
