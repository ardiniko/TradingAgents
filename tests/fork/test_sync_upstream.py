"""T5.4: scripts/sync-upstream.sh against throwaway local git repos (no network)."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "sync-upstream.sh"
DATE = "2026-01-02"
BRANCH = f"sync/upstream-{DATE}"

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git missing")


def _env(**extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_AUTHOR_NAME="t",
        GIT_AUTHOR_EMAIL="t@example.com",
        GIT_COMMITTER_NAME="t",
        GIT_COMMITTER_EMAIL="t@example.com",
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_CONFIG_SYSTEM="/dev/null",
        SYNC_DATE=DATE,
        SYNC_TEST_CMD="true",
    )
    env.update(extra)
    return env


def git(cwd, *args, check=True):
    r = subprocess.run(
        ["git", *args], cwd=cwd, env=_env(), capture_output=True, text=True, check=False
    )
    if check and r.returncode:
        raise AssertionError(f"git {args} failed: {r.stderr}")
    return r


def commit(repo, files, msg="c"):
    for rel, text in files.items():
        p = Path(repo) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg)


@pytest.fixture
def repos(tmp_path):
    bare = tmp_path / "upstream.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    seed = tmp_path / "seed"
    git(tmp_path, "init", "-q", "-b", "main", str(seed))
    commit(
        seed,
        {
            "tradingagents/graph/setup.py": "a\nb\nc\n",
            "tradingagents/other.py": "x\ny\nz\n",
            "README.md": "hi\n",
        },
    )
    git(seed, "tag", "v9.9.9")
    git(seed, "push", "-q", str(bare), "main", "--tags")

    fork = tmp_path / "fork"
    git(tmp_path, "init", "-q", "-b", "main", str(fork))
    git(fork, "remote", "add", "upstream", str(bare))
    git(fork, "fetch", "-q", "upstream", "--no-tags")
    git(fork, "checkout", "-q", "-b", "develop", "upstream/main")
    return type("R", (), {"bare": bare, "seed": seed, "fork": fork})


def upstream_commit(r, files, msg="up"):
    commit(r.seed, files, msg)
    git(r.seed, "push", "-q", str(r.bare), "main")


def run(r, *args, env=None, cwd=None):
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        cwd=cwd or r.fork,
        env=_env(**(env or {})),
        capture_output=True,
        text=True,
        check=False,
    )


def test_script_is_valid_bash():
    assert subprocess.run(["bash", "-n", str(SCRIPT)]).returncode == 0
    if shutil.which("shellcheck"):
        assert subprocess.run(["shellcheck", str(SCRIPT)]).returncode == 0


def test_script_never_pushes_or_touches_main():
    text = SCRIPT.read_text()
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    assert not re.search(r"git\s+push", code)
    assert not re.search(r"--force|-f\b|branch\s+-[dD]|git\s+tag|checkout\s+main", code)


def test_clean_merge_passes(repos):
    upstream_commit(repos, {"new_upstream.py": "n\n"})
    r = run(repos, "--upstream-ref", "upstream/main")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "PASS" in r.stdout
    assert git(repos.fork, "branch", "--show-current").stdout.strip() == BRANCH
    assert (repos.fork / "new_upstream.py").exists()
    # --no-ff: a real merge commit
    assert len(git(repos.fork, "rev-list", "--parents", "-n1", "HEAD").stdout.split()) == 3
    # develop untouched
    assert git(repos.fork, "show", "develop:new_upstream.py", check=False).returncode != 0


def test_check_failure_reports_fail(repos):
    upstream_commit(repos, {"new_upstream.py": "n\n"})
    r = run(repos, env={"SYNC_TEST_CMD": "exit 3"})
    assert r.returncode == 1
    assert "FAIL" in r.stdout


def test_conflict_classifies_seam_vs_unexpected(repos):
    commit(
        repos.fork,
        {"tradingagents/graph/setup.py": "a\nFORK\nc\n", "tradingagents/other.py": "x\nFORK\nz\n"},
    )
    upstream_commit(
        repos,
        {"tradingagents/graph/setup.py": "a\nUP\nc\n", "tradingagents/other.py": "x\nUP\nz\n"},
    )
    r = run(repos)
    assert r.returncode == 2, r.stdout + r.stderr
    assert re.search(r"\[seam\]\s+tradingagents/graph/setup\.py", r.stdout)
    assert re.search(r"\[UNEXPECTED\]\s+tradingagents/other\.py", r.stdout)
    assert "unexpected (non-seam) conflicts: 1" in r.stdout
    # merge left in progress for a human
    assert (repos.fork / ".git" / "MERGE_HEAD").exists()
    assert git(repos.fork, "branch", "--show-current").stdout.strip() == BRANCH


def test_dirty_tree_refused(repos):
    (repos.fork / "README.md").write_text("dirty\n")
    r = run(repos)
    assert r.returncode == 1
    assert "dirty" in r.stderr
    assert git(repos.fork, "branch", "--list", BRANCH).stdout.strip() == ""


def test_existing_branch_refused(repos):
    git(repos.fork, "branch", BRANCH)
    r = run(repos)
    assert r.returncode == 1
    assert "already exists" in r.stderr


def test_missing_base_refused(repos):
    r = run(repos, "--base", "nope")
    assert r.returncode == 1
    assert "does not exist" in r.stderr


def test_no_tags_fetched(repos):
    upstream_commit(repos, {"new_upstream.py": "n\n"})
    git(repos.seed, "tag", "v10.0.0")
    git(repos.seed, "push", "-q", str(repos.bare), "--tags")
    r = run(repos)
    assert r.returncode == 0, r.stdout + r.stderr
    assert git(repos.fork, "tag", "--list").stdout.strip() == ""
    assert "git fetch upstream --no-tags" in r.stdout


def test_never_pushes_upstream_unchanged(repos):
    upstream_commit(repos, {"new_upstream.py": "n\n"})
    before = git(repos.bare, "rev-parse", "main").stdout
    assert run(repos).returncode == 0
    assert git(repos.bare, "rev-parse", "main").stdout == before
    assert git(repos.bare, "branch", "--list").stdout.split() == ["*", "main"] or (
        git(repos.bare, "branch", "--list").stdout.split() == ["main"]
    )
    assert git(repos.fork, "remote").stdout.split() == ["upstream"]


def test_dry_run_changes_nothing(repos):
    head = git(repos.fork, "rev-parse", "HEAD").stdout
    r = run(repos, "--dry-run", "--base", "develop")
    assert r.returncode == 0
    assert "DRY RUN" in r.stdout and BRANCH in r.stdout and "--no-tags" in r.stdout
    assert git(repos.fork, "rev-parse", "HEAD").stdout == head
    assert git(repos.fork, "branch", "--show-current").stdout.strip() == "develop"
    assert git(repos.fork, "branch", "--list", BRANCH).stdout.strip() == ""


def test_unknown_arg_prints_usage(repos):
    r = run(repos, "--bogus")
    assert r.returncode == 1
    assert "Usage:" in r.stderr
