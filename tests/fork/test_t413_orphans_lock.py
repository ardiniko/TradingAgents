"""T4.13: orphan recovery must not touch jobs while another process holds the run lock."""

import logging
import subprocess
import sys

import pytest

from tradingagents.fork import jobs as jm, store
from tradingagents.fork.lock import run_lock

pytestmark = pytest.mark.unit

HOLDER = (
    "import sys, time\n"
    "from tradingagents.fork.lock import run_lock\n"
    "with run_lock(sys.argv[1]):\n"
    "    print('held', flush=True)\n"
    "    time.sleep(60)\n"
)


@pytest.fixture
def home(tmp_path):
    return tmp_path / "fork_home"


@pytest.fixture
def conn(tmp_path):
    c = store.connect(tmp_path / "decisions.db")
    yield c
    c.close()


@pytest.fixture
def holder(home):
    proc = subprocess.Popen([sys.executable, "-c", HOLDER, str(home)], stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "held"
        yield proc
    finally:
        proc.kill()
        proc.wait()


def running_job(conn, home, pid):
    jid = jm.enqueue(conn, "scan", {}, home)
    store.update_job(conn, jid, status="running", pid=pid)
    conn.execute("UPDATE jobs SET started_at = '2000-01-01T00:00:00' WHERE id = ?", (jid,))   # T4.14: old
    conn.commit()
    return jid


def test_lock_held_by_another_process_skips_recovery(conn, home, holder, caplog):
    # A live process that looks like one of ours (own session leader, "tradingagents" in cmdline).
    victim = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)  # tradingagents"],
                              start_new_session=True)
    try:
        jid = running_job(conn, home, victim.pid)
        with caplog.at_level(logging.INFO):
            assert jm.recover_orphans(conn, grace=0.2, home=home) == []
        assert victim.poll() is None, "recovery killed a live job"
        assert store.get_job(conn, jid).status == "running"
        assert "orphan_recovery_skipped_lock_held" in caplog.text
    finally:
        victim.kill()
        victim.wait()


def test_lock_free_recovers_as_before_and_releases_lock(conn, home):
    jid = running_job(conn, home, None)
    assert jm.recover_orphans(conn, grace=0.1, home=home) == [jid]
    job = store.get_job(conn, jid)
    assert (job.status, job.error_category) == ("failed", "orphaned")
    with run_lock(home):  # released after recovery
        pass


def test_recovery_runs_while_holding_the_lock(conn, home, monkeypatch):
    jid = running_job(conn, home, None)
    seen = []
    real = store.update_job

    def spy(*a, **kw):
        try:
            with run_lock(home):
                seen.append("free")
        except Exception:
            seen.append("held")
        return real(*a, **kw)

    monkeypatch.setattr(store, "update_job", spy)
    assert jm.recover_orphans(conn, grace=0.1, home=home) == [jid]
    assert seen == ["held"]


def test_worker_start_passes_its_home(conn, home, holder, tmp_path):
    jid = running_job(conn, home, None)
    w = jm.Worker(tmp_path / "decisions.db", home, grace=0.1)
    w.start()
    try:
        assert store.get_job(conn, jid).status == "running"
    finally:
        w.stop()
