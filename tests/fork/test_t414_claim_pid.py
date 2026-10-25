"""T4.14: claim with pid NULL, set the pid only after spawn; recovery spares fresh NULL-pid rows."""

import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta

import pytest

from tradingagents.fork import jobs as jm, store

pytestmark = pytest.mark.unit


@pytest.fixture
def home(tmp_path):
    return tmp_path / "fork_home"


@pytest.fixture
def conn(tmp_path):
    c = store.connect(tmp_path / "decisions.db")
    yield c
    c.close()


def _iso(delta_s):
    return (datetime.now(UTC) - timedelta(seconds=delta_s)).strftime("%Y-%m-%dT%H:%M:%S")


def _running_null(conn, home, age_s):
    jid = jm.enqueue(conn, "scan", {}, home)
    store.update_job(conn, jid, status="running", pid=None)
    conn.execute("UPDATE jobs SET started_at = ? WHERE id = ?", (_iso(age_s), jid))
    conn.commit()
    return jid


def test_pid_is_null_until_spawn(conn, home, monkeypatch):
    seen = {}

    def fake_spawn(argv, env, log_fd):   # a real child: the worker may killpg it afterwards
        seen["row"] = store.get_job(conn, jid)
        return subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)

    def fake_supervise(self, job, proc):
        seen["after"] = store.get_job(conn, jid)
        return "done", None

    monkeypatch.setattr(jm, "spawn", fake_spawn)
    monkeypatch.setattr(jm.Worker, "_supervise", fake_supervise)
    jid = jm.enqueue(conn, "scan", {}, home)
    w = jm.Worker(None, home)
    w._tick(conn)
    assert seen["row"].status == "running" and seen["row"].pid is None
    assert seen["after"].pid and seen["after"].pid != os.getpid()
    assert store.get_job(conn, jid).status == "done"


def test_fresh_null_pid_row_untouched_by_recovery(conn, home):
    jid = _running_null(conn, home, 5)
    assert jm.recover_orphans(conn, grace=0.1, home=home) == []
    assert store.get_job(conn, jid).status == "running"


def test_old_null_pid_row_failed_without_kills(conn, home, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("must not kill")

    monkeypatch.setattr(jm, "_kill_orphan_group", boom)
    jid = _running_null(conn, home, jm.YOUNG_JOB_AGE + 60)
    assert jm.recover_orphans(conn, grace=0.1, home=home) == [jid]
    row = store.get_job(conn, jid)
    assert row.status == "failed" and row.error_category == "orphaned"


def _victim():
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)  # tradingagents"],
                            start_new_session=True)


def _running_with_pid(conn, home, kind, pid, age_s):
    jid = jm.enqueue(conn, kind, {}, home)
    store.update_job(conn, jid, status="running", pid=pid)
    conn.execute("UPDATE jobs SET started_at = ? WHERE id = ?", (_iso(age_s), jid))
    conn.commit()
    return jid


def test_old_pid_row_recovered_and_group_killed(conn, home):
    victim = _victim()
    try:
        jid = _running_with_pid(conn, home, "scan", victim.pid, jm.YOUNG_JOB_AGE + 60)
        assert jm.recover_orphans(conn, grace=0.2, home=home) == [jid]
        victim.wait(timeout=5)
        row = store.get_job(conn, jid)
        assert row.status == "failed" and row.error_category == "orphaned"
    finally:
        victim.kill()
        victim.wait()


@pytest.mark.parametrize("kind", ["scan", "daily"])
def test_young_scan_daily_row_with_pid_spared(conn, home, kind):
    """The spawn->lock gap: the child holds no run lock yet, so recovery must not kill it."""
    victim = _victim()
    try:
        jid = _running_with_pid(conn, home, kind, victim.pid, 5)
        assert jm.recover_orphans(conn, grace=0.2, home=home) == []
        assert victim.poll() is None
        assert store.get_job(conn, jid).status == "running"
    finally:
        victim.kill()
        victim.wait()


def test_young_analysis_row_with_pid_not_spared(conn, home):
    victim = _victim()
    try:
        jid = _running_with_pid(conn, home, "analysis", victim.pid, 5)
        assert jm.recover_orphans(conn, grace=0.2, home=home) == [jid]
        victim.wait(timeout=5)
        assert store.get_job(conn, jid).status == "failed"
    finally:
        victim.kill()
        victim.wait()
