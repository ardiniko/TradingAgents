"""T2.5: the global run lock (fcntl.flock, non-blocking), tested with two real processes."""

import subprocess
import sys

import pytest

from tradingagents.fork.lock import AlreadyRunning, fork_home, run_lock

HOLDER = """
import sys
from tradingagents.fork.lock import run_lock
with run_lock(sys.argv[1]):
    print("held", flush=True)
    sys.stdin.readline()
"""


def _start_holder(home):
    proc = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(home)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    assert proc.stdout.readline().strip() == "held"
    return proc


def _release(proc):
    proc.stdin.write("\n")
    proc.stdin.flush()
    assert proc.wait(timeout=20) == 0


@pytest.mark.unit
def test_second_process_fails_fast_then_gets_the_lock_after_release(tmp_path):
    proc = _start_holder(tmp_path)
    try:
        with pytest.raises(AlreadyRunning), run_lock(tmp_path):
            pytest.fail("the lock was granted while another process held it")
    finally:
        _release(proc)
    with run_lock(tmp_path):  # released on holder exit
        assert (tmp_path / "run.lock").exists()


@pytest.mark.unit
def test_lock_is_released_when_the_holder_is_killed(tmp_path):
    proc = _start_holder(tmp_path)
    proc.kill()
    proc.wait(timeout=20)
    with run_lock(tmp_path):
        pass


@pytest.mark.unit
def test_same_process_cannot_take_it_twice_and_releases_on_exit(tmp_path):
    with run_lock(tmp_path), pytest.raises(AlreadyRunning), run_lock(tmp_path):
        pytest.fail("re-entered")
    with run_lock(tmp_path):
        pass


@pytest.mark.unit
def test_lock_file_is_private_and_not_inherited_by_children(tmp_path):
    with run_lock(tmp_path):
        assert (tmp_path / "run.lock").stat().st_mode & 0o077 == 0
        # a child process (an analysis run) must not keep the lock alive after the parent
        child = subprocess.run(
            [sys.executable, "-c",
             "import sys\nfrom tradingagents.fork.lock import run_lock\n"
             "try:\n    run_lock(sys.argv[1]).__enter__()\nexcept Exception as e:\n"
             "    print(type(e).__name__)",
             str(tmp_path)],
            capture_output=True, text=True, timeout=30,
        )
        assert child.stdout.strip() == "AlreadyRunning"


@pytest.mark.unit
def test_default_home_follows_fork_home_env(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_FORK_HOME", str(tmp_path / "fh"))
    assert fork_home() == tmp_path / "fh"
    with run_lock():
        assert (tmp_path / "fh" / "run.lock").exists()
    monkeypatch.delenv("TRADINGAGENTS_FORK_HOME")
    assert str(fork_home()).endswith(".tradingagents/fork")
