# ruff: noqa: F811
"""T3.8: the daily runner's robustness must-fixes (DECISIONS #50). No real CLIs, no network."""

import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from tests.fork.test_daily import MONDAY, _alive, env, opts, runs, write_watchlist  # noqa: F401
from tradingagents.fork import daily, lock, paths, scan, store

pytestmark = pytest.mark.unit

DAY = "2026-10-26"


def _wait_for(predicate, timeout=15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def _deciding_runner(sleep=0.0, seen=None):
    """A fake child runner that records a decision, like the real analysis CLI does."""
    def runner(symbol, day, analysts, *, env, log_path, timeout):
        if seen is not None:
            seen.append((symbol, timeout))
        time.sleep(sleep)
        conn = store.connect()
        store.add_decision(conn, run_id=int(env["TRADINGAGENTS_RUN_ID"]), ticker=symbol, trade_date=day,
                           rating="Buy", thesis="t")
        conn.close()
        return {"status": "ok", "returncode": 0, "wall_ms": 1}
    return runner


# --- 1. SIGTERM ---------------------------------------------------------------------------

SIGTERM_SCRIPT = r"""
import os, sys
from datetime import datetime
from tradingagents.fork import daily
daily.health.snapshot = lambda *a, **k: None
daily.scan.analysis_argv = lambda sym, day, analysts: [sys.executable, "-c",
    "import os,time;open(os.environ['CHILD_PID'],'w').write(str(os.getpid()));time.sleep(300)"]
now = datetime.fromisoformat("2026-10-26T13:00:00+00:00")
daily.run(daily.Options(no_scan=True, timeout=120, trigger="timer"), now=now)
"""


def test_sigterm_cancels_the_run_kills_the_child_and_writes_a_digest(tmp_path, monkeypatch):
    write_watchlist("NVDA", "AAPL")
    pidfile = tmp_path / "child.pid"
    monkeypatch.setenv("CHILD_PID", str(pidfile))
    proc = subprocess.Popen([sys.executable, "-c", SIGTERM_SCRIPT], cwd=scan.REPO_ROOT,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        assert _wait_for(lambda: pidfile.exists() and pidfile.read_text().strip()), "child never started"
        child_pid = int(pidfile.read_text())
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert _wait_for(lambda: not _alive(child_pid), timeout=10)
    [run] = runs()
    assert run.status == "cancelled" and run.finished_at is not None
    assert (paths.fork_home() / "digests" / f"{DAY}.md").exists()   # what completed is still reported


def test_sigterm_handler_is_installed_and_restored(env):
    write_watchlist("NVDA")
    before = signal.getsignal(signal.SIGTERM)
    seen = {}

    def runner(symbol, day, analysts, *, env, log_path, timeout):
        seen["handler"] = signal.getsignal(signal.SIGTERM)
        return {"status": "failed", "returncode": 1, "wall_ms": 1}

    daily.run(opts(no_scan=True), now=MONDAY, runner=runner)
    assert seen["handler"] is not before and callable(seen["handler"])
    with pytest.raises(KeyboardInterrupt):
        seen["handler"](signal.SIGTERM, None)
    assert signal.getsignal(signal.SIGTERM) is before


# --- 2. per-day idempotency ---------------------------------------------------------------

def test_second_run_for_the_same_day_is_a_noop_unless_forced(env, capsys):
    write_watchlist("NVDA")
    assert daily.run(opts(no_scan=True), now=MONDAY, runner=_deciding_runner()) == 0
    capsys.readouterr()
    ran = []
    assert daily.run(opts(no_scan=True), now=MONDAY, runner=_deciding_runner(seen=ran)) == 0
    assert f"already ran for {DAY}" in capsys.readouterr().out
    assert ran == [] and len(runs()) == 1

    assert daily.run(opts(no_scan=True, force=True), now=MONDAY, runner=_deciding_runner(seen=ran)) == 0
    assert [s for s, _ in ran] == ["NVDA"] and len(runs()) == 2


def test_a_failed_or_cancelled_earlier_run_does_not_block_a_rerun(env):
    write_watchlist("NVDA")

    def failing(symbol, day, analysts, *, env, log_path, timeout):
        return {"status": "failed", "returncode": 1, "wall_ms": 1}

    assert daily.run(opts(no_scan=True), now=MONDAY, runner=failing) == 1   # all failed
    ran = []
    assert daily.run(opts(no_scan=True), now=MONDAY, runner=_deciding_runner(seen=ran)) == 0
    assert [s for s, _ in ran] == ["NVDA"]


# --- 3. daily deadline --------------------------------------------------------------------

def test_deadline_skips_the_remaining_tickers_and_still_writes_the_digest(env):
    write_watchlist("NVDA", "AAPL", "MSFT")
    ran = []
    code = daily.run(opts(no_scan=True, deadline_min=0.002), now=MONDAY,
                     runner=_deciding_runner(sleep=0.3, seen=ran))   # 0.12 s budget, first ticker takes 0.3 s
    assert code == 0
    assert [s for s, _ in ran] == ["NVDA"]
    [run] = runs()
    assert run.status == "degraded"
    assert [(t["symbol"], t["status"]) for t in run.notes["tickers"]] == [
        ("NVDA", "ok"), ("AAPL", "skipped_deadline"), ("MSFT", "skipped_deadline")]
    md = (paths.fork_home() / "digests" / f"{DAY}.md").read_text()
    assert "AAPL" in md and "MSFT" in md


def test_child_timeout_is_clamped_to_the_time_left(env):
    write_watchlist("NVDA")
    ran = []
    daily.run(opts(no_scan=True, deadline_min=1, timeout=3600), now=MONDAY, runner=_deciding_runner(seen=ran))
    [(_, timeout)] = ran
    assert 0 < timeout <= 60


def test_default_deadline_is_below_the_unit_timeout():
    assert daily.Options().deadline_min == 210 and daily.Options().deadline_min < 4 * 60


# --- 4. startup hygiene -------------------------------------------------------------------

def test_stale_running_runs_and_dead_jobs_are_failed_at_startup(env):
    write_watchlist("NVDA")
    conn = store.connect()
    old = store.start_run(conn, "daily", "timer", started_at="2020-01-01T00:00:00")
    fresh = store.start_run(conn, "scan", "cli")
    dead_old = store.enqueue_job(conn, "analysis")
    live_old = store.enqueue_job(conn, "analysis")
    dead_fresh = store.enqueue_job(conn, "analysis")
    for job_id, pid in ((dead_old, 999_999_999), (live_old, os.getpid()), (dead_fresh, 999_999_999)):
        store.update_job(conn, job_id, status="running", pid=pid)
    conn.execute("UPDATE jobs SET started_at = '2020-01-01T00:00:00' WHERE id IN (?, ?)", (dead_old, live_old))
    conn.execute("UPDATE jobs SET started_at = ? WHERE id = ?", (store.now_iso(), dead_fresh))
    conn.commit()
    conn.close()

    assert daily.run(opts(no_scan=True), now=MONDAY, runner=_deciding_runner()) == 0

    conn = store.connect()
    rows = {r.id: r for r in store.recent_runs(conn, 20)}
    assert (rows[old].status, rows[old].error_category) == ("failed", "stale") and rows[old].finished_at
    assert rows[fresh].status == "running"
    assert (store.get_job(conn, dead_old).status, store.get_job(conn, dead_old).error_category) == ("failed", "stale")
    assert store.get_job(conn, live_old).status == "running"      # its pid is alive
    assert store.get_job(conn, dead_fresh).status == "running"    # not older than the deadline
    conn.close()


# --- 5. bounded lock wait -----------------------------------------------------------------

def _hold_lock(release: threading.Event, held: threading.Event):
    with lock.run_lock():
        held.set()
        release.wait(30)


def test_timer_run_waits_for_the_lock_then_runs(env):
    write_watchlist("NVDA")
    release, held = threading.Event(), threading.Event()
    holder = threading.Thread(target=_hold_lock, args=(release, held))
    holder.start()
    assert held.wait(5)
    threading.Timer(0.4, release.set).start()
    try:
        code = daily.run(opts(no_scan=True, trigger="timer", lock_wait_min=0.5, lock_poll=0.05), now=MONDAY,
                         runner=_deciding_runner())
    finally:
        release.set()
        holder.join()
    assert code == 0 and [r.status for r in runs()] == ["ok"]


def test_timer_run_gives_up_after_the_wait_with_exit_3(env, capsys):
    write_watchlist("NVDA")
    release, held = threading.Event(), threading.Event()
    holder = threading.Thread(target=_hold_lock, args=(release, held))
    holder.start()
    assert held.wait(5)
    started = time.monotonic()
    try:
        code = daily.run(opts(no_scan=True, trigger="timer", lock_wait_min=0.005, lock_poll=0.05), now=MONDAY,
                         runner=_deciding_runner())
        waited = time.monotonic() - started
    finally:
        release.set()
        holder.join()
    assert code == 3 and 0.2 < waited < 5 and runs() == []
    assert "already running" in capsys.readouterr().err


def test_cli_trigger_fails_fast_on_a_held_lock(env):
    write_watchlist("NVDA")
    release, held = threading.Event(), threading.Event()
    holder = threading.Thread(target=_hold_lock, args=(release, held))
    holder.start()
    assert held.wait(5)
    started = time.monotonic()
    try:
        code = daily.run(opts(no_scan=True, trigger="cli", lock_wait_min=5, lock_poll=5), now=MONDAY,
                         runner=_deciding_runner())
    finally:
        release.set()
        holder.join()
    assert code == 3 and time.monotonic() - started < 2


def test_defaults_wait_twenty_minutes_polling_every_fifteen_seconds():
    o = daily.Options()
    assert (o.lock_wait_min, o.lock_poll) == (20, 15)


# --- 6. run_group kills what outlives the child -------------------------------------------

def test_run_group_kills_a_grandchild_after_a_normal_exit(tmp_path):
    pidfile = tmp_path / "gc.pid"
    code = (
        "import subprocess,sys;"
        "gc=subprocess.Popen([sys.executable,'-c','import signal,time;"
        "signal.signal(signal.SIGTERM,signal.SIG_IGN);time.sleep(300)']);"
        f"open({str(pidfile)!r},'w').write(str(gc.pid))"
    )
    status, rc = scan.run_group([sys.executable, "-c", code], env=os.environ.copy(), timeout=30)
    assert (status, rc) == ("ok", 0)
    pid = int(pidfile.read_text())
    assert _wait_for(lambda: not _alive(pid), timeout=5)
