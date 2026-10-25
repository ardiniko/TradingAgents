"""T4.10: Jobs gated behind an env switch, orphan recovery, kill grace, timer fairness, middleware."""

import contextlib
import os
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tradingagents.fork import daily, jobs as jm, scan, store
from tradingagents.fork.dashboard.app import create_app
from tradingagents.fork.dashboard.routes import jobs as job_routes

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)
LOCAL = {"Origin": "http://127.0.0.1"}
ENV = "TRADINGAGENTS_DASHBOARD_JOBS"

pytestmark = pytest.mark.unit


def wait_for(pred, timeout=20.0, step=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = pred()
        if value:
            return value
        time.sleep(step)
    raise AssertionError("condition not met in time")


def dead(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z"
    except OSError:
        return True


@pytest.fixture(autouse=True)
def _no_autostart(monkeypatch):
    monkeypatch.setattr(job_routes, "AUTOSTART", False)
    monkeypatch.delenv(ENV, raising=False)


@pytest.fixture
def paths(tmp_path):
    return {"db": tmp_path / "decisions.db", "home": tmp_path / "fork_home", "root": tmp_path}


@pytest.fixture
def conn(paths):
    c = store.connect(paths["db"])
    yield c
    c.close()


@pytest.fixture
def client(paths):
    app = create_app(db_path=paths["db"], fork_home=paths["home"], results_dir=paths["root"] / "results",
                     now=lambda: NOW)
    with TestClient(app, base_url="http://127.0.0.1", follow_redirects=False) as c:
        yield c


def queue(conn, paths, kind="scan"):
    return jm.enqueue(conn, kind, {}, paths["home"])


# --- 1. gated ----------------------------------------------------------------------------------

def test_default_is_off(monkeypatch):
    assert jm.jobs_enabled() is False
    for value in ("", "0", "true", "yes", "2"):
        monkeypatch.setenv(ENV, value)
        assert jm.jobs_enabled() is False
    monkeypatch.setenv(ENV, "1")
    assert jm.jobs_enabled() is True


def test_disabled_page_is_read_only_with_a_notice(client, conn, paths):
    queue(conn, paths)
    res = client.get("/jobs")
    assert res.status_code == 200
    assert "Jobs are disabled; set TRADINGAGENTS_DASHBOARD_JOBS=1" in res.text
    assert str(scan.REPO_ROOT) in res.text and "release clone for production" in res.text
    assert 'id="job-form"' not in res.text and 'name="ticker"' not in res.text
    assert "/cancel" not in res.text   # no Stop / Cancel buttons either
    assert 'data-job="1"' in res.text   # the queue is still readable


def test_disabled_posts_return_503_with_a_styled_page(client, conn, paths):
    jid = queue(conn, paths)
    for res in (client.post("/jobs", data={"kind": "scan"}, headers=LOCAL),
                client.post(f"/jobs/{jid}/cancel", headers=LOCAL)):
        assert res.status_code == 503
        assert "<html" in res.text and "TRADINGAGENTS_DASHBOARD_JOBS=1" in res.text
    assert [j.status for j in store.list_jobs(conn)] == ["queued"]


def test_disabled_never_starts_the_worker(paths, monkeypatch):
    started = []

    class Spy:
        def __init__(self, *a, **k): ...
        def start(self): started.append("start")
        def stop(self, timeout=15.0): started.append(("stop", timeout))
        def wake(self): ...

    monkeypatch.setattr(job_routes, "AUTOSTART", True)
    monkeypatch.setattr(jm, "Worker", Spy)
    app = create_app(db_path=paths["db"], fork_home=paths["home"], now=lambda: NOW)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        c.get("/jobs")
    assert started == []


def test_enabled_shows_form_repo_path_and_accepts_posts(client, monkeypatch):
    monkeypatch.setenv(ENV, "1")
    page = client.get("/jobs").text
    assert 'id="job-form"' in page and "Jobs are disabled" not in page
    assert f"Jobs run from {scan.REPO_ROOT}" in page
    assert client.post("/jobs", data={"kind": "scan"}, headers=LOCAL).status_code == 303


def test_enabled_lifespan_starts_and_stops_the_worker_with_a_45s_timeout(paths, monkeypatch):
    seen = []

    class Spy:
        def __init__(self, *a, **k): ...
        def start(self): seen.append("start")
        def stop(self, timeout=15.0): seen.append(("stop", timeout))

    monkeypatch.setenv(ENV, "1")
    monkeypatch.setattr(job_routes, "AUTOSTART", True)
    monkeypatch.setattr(jm, "Worker", Spy)
    app = create_app(db_path=paths["db"], fork_home=paths["home"], now=lambda: NOW)
    with TestClient(app):
        assert seen == ["start"]
    assert seen == ["start", ("stop", 45)]


# --- 2. orphan recovery -------------------------------------------------------------------------

def _spawn(tmp_path, *, name="tradingagents_fake_child.py", session=True):
    script = tmp_path / name
    script.write_text("import time\ntime.sleep(120)\n")
    return subprocess.Popen([sys.executable, str(script)], start_new_session=session)


def _running_job(conn, paths, pid):
    jid = queue(conn, paths)
    store.claim_next_job(conn)
    store.update_job(conn, jid, pid=pid)
    # backdate past YOUNG_JOB_AGE: recovery spares young scan/daily rows (T4.16)
    old = (datetime.now(UTC) - timedelta(seconds=jm.YOUNG_JOB_AGE + 60)).strftime("%Y-%m-%dT%H:%M:%S")
    conn.execute("UPDATE jobs SET started_at = ? WHERE id = ?", (old, jid))
    conn.commit()
    return jid


def test_orphan_of_ours_is_killed_then_marked_failed(paths, conn, tmp_path):
    child = _spawn(tmp_path)
    try:
        jid = _running_job(conn, paths, child.pid)
        assert jm.recover_orphans(conn, grace=0.5) == [jid]
        child.wait(timeout=5)   # reaped: it was really killed
        job = store.get_job(conn, jid)
        assert (job.status, job.error_category) == ("failed", "orphaned")
    finally:
        child.kill()
        child.wait()


def test_orphan_kill_takes_the_whole_group_and_escalates(paths, conn, tmp_path):
    script = tmp_path / "tradingagents_stubborn.py"
    script.write_text(
        "import signal, subprocess, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        f"open({str(tmp_path / 'grand.pid')!r}, 'w').write(str(g.pid))\n"
        "time.sleep(120)\n")
    child = subprocess.Popen([sys.executable, str(script)], start_new_session=True)
    try:
        jid = _running_job(conn, paths, child.pid)
        grand = int(wait_for(lambda: (tmp_path / "grand.pid").exists() and (tmp_path / "grand.pid").read_text()))
        jm.recover_orphans(conn, grace=0.3)
        child.wait(timeout=5)
        wait_for(lambda: dead(grand))
        assert store.get_job(conn, jid).error_category == "orphaned"
    finally:
        child.kill()
        child.wait()


def test_alive_pid_that_is_not_ours_is_not_killed(paths, conn, tmp_path):
    stranger = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    same_group = _spawn(tmp_path, session=False)   # looks like ours but is not a group leader
    try:
        a = _running_job(conn, paths, stranger.pid)
        b = _running_job(conn, paths, same_group.pid)
        jm.recover_orphans(conn, grace=0.3)
        assert stranger.poll() is None and same_group.poll() is None
        for jid in (a, b):
            job = store.get_job(conn, jid)
            assert (job.status, job.error_category) == ("failed", "orphaned")
    finally:
        for p in (stranger, same_group):
            p.kill()
            p.wait()


def test_our_own_pid_is_never_killed(paths, conn):
    jid = _running_job(conn, paths, os.getpid())
    assert jm.recover_orphans(conn, grace=0.1) == [jid]
    assert store.get_job(conn, jid).error_category == "orphaned"


# --- 3. kill grace -------------------------------------------------------------------------------

def test_worker_grace_for_scan_and_daily_is_three_times_kill_grace(paths, monkeypatch):
    monkeypatch.setattr(scan, "KILL_GRACE", 2.0)
    w = jm.Worker(paths["db"], paths["home"])
    assert w.grace_for("scan") == w.grace_for("daily") == 6.0
    assert w.grace_for("analysis") == 2.0


DAILY_CHILD = r'''
import os, signal, subprocess, sys, time
delay = float(sys.argv[1]); root = sys.argv[2]
grand = subprocess.Popen([sys.executable, "-c",
    "import signal,time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(120)"],
    start_new_session=True)   # its own session: only this child can clean it up
open(os.path.join(root, "grandchild.pid"), "w").write(str(grand.pid))
def term(*_):
    time.sleep(delay)   # like run_group: wait KILL_GRACE, then kill the grandchildren
    os.killpg(grand.pid, signal.SIGKILL)
    os._exit(0)
signal.signal(signal.SIGTERM, term)
print("started", flush=True)
time.sleep(120)
'''


def test_cancelled_daily_child_gets_time_to_clean_up_its_grandchildren(paths, conn, monkeypatch):
    monkeypatch.setattr(scan, "KILL_GRACE", 1.0)
    script = paths["root"] / "daily_child.py"
    script.write_text(DAILY_CHILD)
    monkeypatch.setattr(jm, "build_command", lambda job: (
        [sys.executable, str(script), "1.5", str(paths["root"])], dict(os.environ)))
    worker = jm.Worker(paths["db"], paths["home"], poll=0.05, post_run_cooldown=0)
    jid = queue(conn, paths, "daily")
    worker.start()
    try:
        worker.wake()
        wait_for(lambda: store.get_job(conn, jid).status == "running")
        pid_file = paths["root"] / "grandchild.pid"
        grand = int(wait_for(lambda: pid_file.exists() and pid_file.read_text()))
        time.sleep(0.3)   # the child has installed its handler
        assert worker.request_cancel(jid)
        wait_for(lambda: store.get_job(conn, jid).status == "cancelled", timeout=15)
        wait_for(lambda: dead(grand), timeout=5)
    finally:
        worker.stop()
        with contextlib.suppress(ProcessLookupError, FileNotFoundError, ValueError):
            os.kill(int(Path(paths["root"] / "grandchild.pid").read_text()), signal.SIGKILL)


# --- 4. no timer starvation ---------------------------------------------------------------------

def test_worker_waits_lock_poll_plus_two_after_a_job_ran(paths, conn, monkeypatch):
    now = {"t": 1000.0}
    monkeypatch.setattr(jm, "build_command", lambda job: ([sys.executable, "-c", "pass"], dict(os.environ)))
    worker = jm.Worker(paths["db"], paths["home"], monotonic=lambda: now["t"])
    assert worker.post_run_cooldown == daily.LOCK_POLL + 2
    first, second = queue(conn, paths, "analysis"), queue(conn, paths, "analysis")
    assert worker.tick(conn) == "ran"
    assert store.get_job(conn, first).status == "done"
    worker.wake()   # an enqueue wakes the worker but must not skip the wait
    assert worker.tick(conn) == "waiting"
    now["t"] += daily.LOCK_POLL + 1
    assert worker.tick(conn) == "waiting"
    now["t"] += 1.5
    assert worker.tick(conn) == "ran"
    assert store.get_job(conn, second).status == "done"


# --- 5. middleware ---------------------------------------------------------------------------------

@pytest.mark.parametrize("method", ["get", "post"])
def test_cross_site_is_refused_unless_it_is_a_navigation(client, method):
    call = getattr(client, method)
    res = call("/health", headers={"Sec-Fetch-Site": "cross-site"})
    assert res.status_code == 403 and "content-security-policy" in res.headers
    assert call("/health", headers={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "cors"}).status_code == 403
    assert call("/health", headers={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "no-cors"}).status_code == 403


def test_cross_site_navigation_and_same_origin_pass(client):
    assert client.get("/health", headers={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"}).status_code == 200
    assert client.get("/health", headers={"Sec-Fetch-Site": "same-origin"}).status_code == 200
    assert client.get("/health", headers={"Sec-Fetch-Site": "none", "Sec-Fetch-Mode": "navigate"}).status_code == 200


def test_referrer_policy_is_same_origin(client):
    assert client.get("/").headers["referrer-policy"] == "same-origin"


def test_origin_null_is_always_refused_even_with_same_origin_fetch_metadata(client, monkeypatch):
    monkeypatch.setenv(ENV, "1")
    for headers in ({"Origin": "null"}, {"Origin": "null", "Sec-Fetch-Site": "same-origin"}):
        assert client.post("/jobs", data={"kind": "scan"}, headers=headers).status_code == 403
    assert not hasattr(job_routes, "write_allowed")


@pytest.mark.parametrize("ticker", ["-A", ".A", "=X", "A" * 16, "-h", "--version"])
def test_ticker_needs_a_leading_alphanumeric_or_caret(ticker):
    with pytest.raises(jm.JobError):
        jm.validate("analysis", ticker, "2026-10-23", now=NOW)


@pytest.mark.parametrize("ticker", ["A", "BRK-B", "^GSPC", "EURUSD=X", "BTC-USD", "9988.HK"])
def test_ticker_shapes_still_accepted(ticker):
    assert jm.validate("analysis", ticker, "2026-10-23", now=NOW)["ticker"] == ticker
