#!/usr/bin/env bash
# Upstream sync: merge upstream/main into a dated sync branch cut from the base.
# Never pushes, never touches main, never forces or deletes anything.
# Exit: 0 merged + checks PASS, 1 checks FAIL / usage / precondition, 2 merge conflicts (merge left in progress).
set -uo pipefail

BASE="develop"
UPSTREAM_REF="upstream/main"
DRY_RUN=0

# Fork seams: the only upstream files the fork edits (docs/ARCHITECTURE.md "Upstream seams").
SEAMS=(
  tradingagents/llm_clients/factory.py
  tradingagents/llm_clients/claude_code_client.py
  tradingagents/graph/setup.py
  tradingagents/graph/trading_graph.py
  tradingagents/agents/state.py
  tradingagents/agents/analysts/sentiment_analyst.py
  cli/main.py
  tests/conftest.py
  pyproject.toml
  .env.example
  .gitignore
)

usage() {
  cat <<'EOF'
Usage: scripts/sync-upstream.sh [--dry-run] [--base BRANCH] [--upstream-ref REF]

Merge upstream into a new sync/upstream-<YYYY-MM-DD> branch cut from BASE.

  --dry-run            print the plan only; change nothing
  --base BRANCH        branch to cut the sync branch from (default: develop)
  --upstream-ref REF   ref to merge (default: upstream/main)
  -h, --help           show this help

Steps: refuse a dirty tree; git fetch upstream --no-tags; create the sync
branch; git merge --no-ff REF. On conflict: list conflicted files (fork seam vs
unexpected) and stop with the merge in progress (exit 2). On a clean merge run
uv sync, pytest, pytest -m e2e, ruff and print PASS/FAIL (exit 0/1).
Never pushes, never touches main. Env SYNC_TEST_CMD replaces the check commands.
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --base) BASE="${2:?--base needs a value}"; shift ;;
    --upstream-ref) UPSTREAM_REF="${2:?--upstream-ref needs a value}"; shift ;;
    -h | --help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 1 ;;
  esac
  shift
done

DATE="${SYNC_DATE:-$(date +%F)}"
BRANCH="sync/upstream-${DATE}"
REMOTE="${UPSTREAM_REF%%/*}"

is_seam() {
  local f="$1" s
  for s in "${SEAMS[@]}"; do
    [ "$f" = "$s" ] && return 0
  done
  return 1
}

if [ "$DRY_RUN" -eq 1 ]; then
  echo "DRY RUN: nothing will be changed."
  echo "plan:"
  echo "  1. require a clean working tree"
  echo "  2. git fetch ${REMOTE} --no-tags"
  echo "  3. git checkout -b ${BRANCH} ${BASE}"
  echo "  4. git merge --no-ff ${UPSTREAM_REF}"
  echo "  5. on conflict: list conflicted files (seam vs unexpected), stop, exit 2"
  echo "  6. on clean merge: uv sync; uv run pytest -q; uv run pytest -m e2e -q; uv run ruff check ."
  echo "  never pushes, never touches main."
  exit 0
fi

if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  echo "refusing to run: working tree is dirty. Commit or stash first." >&2
  exit 1
fi
if git rev-parse -q --verify "refs/heads/${BRANCH}" >/dev/null; then
  echo "refusing to run: branch ${BRANCH} already exists." >&2
  exit 1
fi
if ! git rev-parse -q --verify "refs/heads/${BASE}" >/dev/null; then
  echo "base branch ${BASE} does not exist." >&2
  exit 1
fi

echo "==> git fetch ${REMOTE} --no-tags"
git fetch "${REMOTE}" --no-tags || { echo "fetch failed" >&2; exit 1; }
git rev-parse -q --verify "${UPSTREAM_REF}^{commit}" >/dev/null \
  || { echo "upstream ref ${UPSTREAM_REF} not found after fetch." >&2; exit 1; }

echo "==> git checkout -b ${BRANCH} ${BASE}"
git checkout -q -b "${BRANCH}" "${BASE}" || { echo "could not create ${BRANCH}" >&2; exit 1; }

echo "==> git merge --no-ff ${UPSTREAM_REF}"
if ! git merge --no-ff --no-edit "${UPSTREAM_REF}"; then
  mapfile -t CONFLICTS < <(git diff --name-only --diff-filter=U)
  if [ "${#CONFLICTS[@]}" -eq 0 ]; then
    echo "merge failed without conflicts; see output above." >&2
    exit 1
  fi
  echo
  echo "MERGE CONFLICTS: ${#CONFLICTS[@]} file(s)"
  unexpected=0
  for f in "${CONFLICTS[@]}"; do
    if is_seam "$f"; then
      echo "  [seam]       $f"
    else
      echo "  [UNEXPECTED] $f"
      unexpected=$((unexpected + 1))
    fi
  done
  echo "unexpected (non-seam) conflicts: ${unexpected}"
  echo "Merge left in progress on ${BRANCH}. Resolve, 'git commit', then re-run the checks by hand."
  exit 2
fi

echo "==> merge clean; running checks"
FAILED=0
run() {
  echo "--> $*"
  if ! "$@"; then
    echo "FAILED: $*"
    FAILED=1
  fi
}
if [ -n "${SYNC_TEST_CMD:-}" ]; then
  run bash -c "${SYNC_TEST_CMD}"
else
  run uv sync
  run uv run pytest -q
  run uv run pytest -m e2e -q
  run uv run ruff check .
fi

if [ "$FAILED" -eq 0 ]; then
  echo "PASS: ${BRANCH} merged ${UPSTREAM_REF} and checks are green. Review, then merge into ${BASE} yourself."
  exit 0
fi
echo "FAIL: ${BRANCH} merged ${UPSTREAM_REF} but checks failed."
exit 1
