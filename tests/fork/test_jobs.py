"""T4.5: job queue, worker and the /jobs routes, driven by a fake child (never claude/grok/codex)."""

import os
import stat
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tradingagents.fork import jobs as jm, scan, store
from tradingagents.fork.dashboard.app import create_app
from tradingagents.fork.dashboard.routes import jobs as job_routes
from tradingagents.fork.lock import run_lock

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)   # a Monday, NYSE open
LOCAL = {"Origin": "http://127.0.0.1"}

FAKE_CHILD = r'''
import os, signal, subprocess, sys, time
mode, root = sys.argv[1], sys.argv[2]
if mode == "lockprobe":
    from tradingagents.fork.lock import AlreadyRunning, run_lock
    try:
        with run_lock(os.environ["FORK_HOME_FOR_TEST"]):
            print("lock: free", flush=True)
    except AlreadyRunning:
        print("lock: held", flush=True)
    sys.exit(0)
if mode in ("hang", "stubborn"):
    if mode == "stubborn":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    grand = subprocess.Popen([sys.executable, "-c",
        "import signal,time\nif %r == 'stubborn': signal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(120)" % mode])
    with open(os.path.join(root, "grandchild.pid"), "w") as f:
        f.write(str(grand.pid))
    print("child started", flush=True)
    time.sleep(120)
print("line one", flush=True)
print("line two <b>bold</b>", flush=True)
sys.exit({"ok": 0, "fail": 2, "lock3": 3}.get(mode, 0))
'''


def wait_for(pred, timeout=20.0, step=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = pred()
        if value:
            return value
        time.sleep(step)
    raise AssertionError("condition not met in time")


def gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:   # a zombie nobody reaped still counts as dead
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z"
    except OSError:
        return True


@pytest.fixture
def paths(tmp_path):
    return {"db": tmp_path / "decisions.db", "home": tmp_path / "fork_home", "root": tmp_path}


@pytest.fixture
def conn(paths):
    c = store.connect(paths["db"])
    yield c
    c.close()


@pytest.fixture
def child(paths, monkeypatch):
    """Patch the worker's command builder to run the fake child in the given mode."""
    script = paths["root"] / "fake_child.py"
    script.write_text(FAKE_CHILD)
    mode = {"value": "ok"}

    def build(job):
        env = dict(os.environ, FORK_HOME_FOR_TEST=str(paths["home"]))
        return [sys.executable, str(script), mode["value"], str(paths["root"])], env

    monkeypatch.setattr(jm, "build_command", build)
    return mode


@pytest.fixture(autouse=True)
def _no_autostart(monkeypatch):
    monkeypatch.setattr(job_routes, "AUTOSTART", False)


@pytest.fixture
def clock():
    return {"now": NOW}


@pytest.fixture
def app(paths, clock):
    return create_app(db_path=paths["db"], fork_home=paths["home"], results_dir=paths["root"] / "results",
                      now=lambda: clock["now"])


@pytest.fixture
def client(app):
    with TestClient(app, base_url="http://127.0.0.1", follow_redirects=False) as c:
        yield c


def worker_for(paths, **kw):
    kw.setdefault("grace", 0.5)
    return jm.Worker(paths["db"], paths["home"], **kw)


def queue(conn, paths, kind="analysis", **params):
    params = params or ({"ticker": "NVDA", "date": "2026-10-23"} if kind == "analysis" else {})
    return jm.enqueue(conn, kind, params, paths["home"])


# --- validation ---------------------------------------------------------------------------------

@pytest.mark.unit
@pytest.mark.parametrize("ticker, expected", [("nvda", "NVDA"), (" btc-usd ", "BTC-USD"), ("^GSPC", "^GSPC"),
                                              ("BRK.B", "BRK.B"), ("EURUSD=X", "EURUSD=X"), ("A" * 15, "A" * 15)])
def test_ticker_is_uppercased_and_accepted(ticker, expected):
    assert jm.validate("analysis", ticker, "2026-10-23", now=NOW) == {"ticker": expected, "date": "2026-10-23"}


@pytest.mark.unit
@pytest.mark.parametrize("ticker", ["", "   ", "A" * 16, "NV DA", "nvda;ls", "$NVDA", "../etc", "NV\nDA", "ÅÄÖ", "<b>"])
def test_bad_tickers_are_rejected(ticker):
    with pytest.raises(jm.JobError) as exc:
        jm.validate("analysis", ticker, "2026-10-23", now=NOW)
    assert exc.value.field == "ticker" and exc.value.status == 400


@pytest.mark.unit
@pytest.mark.parametrize("day", ["2026-13-01", "2026-02-30", "26-10-23", "2026/10/23", "20261023", "yesterday",
                                 "2026-10-27", "2099-01-01", "２０２６-10-23"])
def test_bad_or_future_dates_are_rejected(day):
    with pytest.raises(jm.JobError) as exc:
        jm.validate("analysis", "NVDA", day, now=NOW)
    assert exc.value.field == "date"


@pytest.mark.unit
def test_date_may_be_today_in_new_york_and_defaults_to_the_last_session():
    late = datetime(2026, 10, 27, 2, 0, tzinfo=UTC)   # 22:00 on the 26th in New York
    assert jm.validate("analysis", "NVDA", "2026-10-26", now=late)["date"] == "2026-10-26"
    with pytest.raises(jm.JobError):
        jm.validate("analysis", "NVDA", "2026-10-27", now=late)
    assert jm.validate("analysis", "NVDA", "", now=NOW)["date"] == "2026-10-26"
    sunday = datetime(2026, 10, 25, 15, 0, tzinfo=UTC)
    assert jm.validate("analysis", "NVDA", "", now=sunday)["date"] == "2026-10-23"   # Friday's session


@pytest.mark.unit
def test_kind_must_be_known_and_scan_daily_take_no_options():
    for bad in ("", "shell", "ANALYSIS", "analysis;scan"):
        with pytest.raises(jm.JobError):
            jm.validate(bad, "NVDA", "2026-10-23", now=NOW)
    assert jm.validate("scan", "../../x", "nonsense", now=NOW) == {}
    assert jm.validate("daily", "", "", now=NOW) == {}


@pytest.mark.unit
def test_commands_pass_every_option_explicitly_and_scrub_api_keys(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("XAI_API_KEY", "")
    job = store.Job(id=1, kind="analysis", status="running", created_at="t", params={"ticker": "NVDA", "date": "2026-10-23"})
    argv, env = jm.build_command(job)
    assert argv == scan.analysis_argv("NVDA", "2026-10-23", scan.analysts_for("NVDA"))
    assert env["TRADINGAGENTS_RUN_TRIGGER"] == "dashboard"
    assert "ANTHROPIC_API_KEY" not in env and "XAI_API_KEY" not in env
    scan_argv, _ = jm.build_command(store.Job(id=2, kind="scan", status="running", created_at="t"))
    assert scan_argv[-5:] == ["scan", "--top", "15", "--analyze-top", "0"]
    daily_argv, _ = jm.build_command(store.Job(id=3, kind="daily", status="running", created_at="t"))
    assert daily_argv[-7:] == ["daily", "--profile", "lean", "--analyze-top", "0", "--trigger", "cli"]


# --- routes: enqueue ----------------------------------------------------------------------------

@pytest.mark.unit
def test_page_renders_form_with_last_session_default(client):
    res = client.get("/jobs")
    assert res.status_code == 200
    assert 'value="2026-10-26"' in res.text and 'name="ticker"' in res.text
    for kind in jm.KINDS:
        assert f'id="kind-{kind}"' in res.text
    assert "Nothing queued" in res.text
    assert 'hx-trigger="every 2s"' not in res.text   # nothing active: no polling


@pytest.mark.unit
def test_post_enqueues_an_analysis_and_redirects(client, conn):
    res = client.post("/jobs", data={"kind": "analysis", "ticker": "nvda", "date": "2026-10-23"}, headers=LOCAL)
    assert res.status_code == 303 and res.headers["location"] == "/jobs?queued=1"
    job = store.get_job(conn, 1)
    assert (job.kind, job.status, job.params) == ("analysis", "queued", {"ticker": "NVDA", "date": "2026-10-23"})
    assert job.log_path.endswith("logs/jobs/1.log")
    page = client.get(res.headers["location"])
    assert "Job #1 queued" in page.text and 'data-job="1"' in page.text and 'hx-trigger="every 2s"' in page.text


@pytest.mark.unit
def test_post_scan_and_daily_need_no_ticker(client, conn):
    for kind in ("scan", "daily"):
        assert client.post("/jobs", data={"kind": kind}, headers=LOCAL).status_code == 303
        client.app.state.jobs_last_enqueue = None
    assert [(j.kind, j.params) for j in reversed(store.list_jobs(conn))] == [("scan", {}), ("daily", {})]


@pytest.mark.unit
@pytest.mark.parametrize("data, needle", [
    ({"kind": "analysis", "ticker": "NV DA", "date": "2026-10-23"}, "Enter a ticker"),
    ({"kind": "analysis", "ticker": "", "date": ""}, "Enter a ticker"),
    ({"kind": "analysis", "ticker": "NVDA", "date": "2026-10-30"}, "cannot be in the future"),
    ({"kind": "analysis", "ticker": "NVDA", "date": "soon"}, "YYYY-MM-DD"),
    ({"kind": "rm -rf", "ticker": "NVDA"}, "Choose what to run"),
    ({}, "Choose what to run"),
])
def test_invalid_form_is_a_styled_400_and_enqueues_nothing(client, conn, data, needle):
    res = client.post("/jobs", data=data, headers=LOCAL)
    assert res.status_code == 400 and needle in res.text
    assert 'class="notice tone-neg"' in res.text and "<html" in res.text
    assert store.list_jobs(conn) == []


@pytest.mark.unit
def test_invalid_form_keeps_what_was_typed_escaped(client):
    res = client.post("/jobs", data={"kind": "analysis", "ticker": '"><script>x</script>', "date": ""}, headers=LOCAL)
    assert res.status_code == 400
    assert "<script>x" not in res.text and "&lt;SCRIPT&gt;" in res.text


@pytest.mark.unit
@pytest.mark.parametrize("headers", [{"Origin": "http://evil.example"}, {"Origin": "https://127.0.0.1"},
                                     {"Origin": "http://127.0.0.1:9"}, {"Origin": "null"},
                                     {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"}])
def test_foreign_origin_or_cross_site_is_403(client, conn, headers):
    res = client.post("/jobs", data={"kind": "scan"}, headers=headers)
    assert res.status_code == 403 and store.list_jobs(conn) == []
    queue(conn, {"home": client.app.state.fork_home})   # something to cancel
    assert client.post("/jobs/1/cancel", headers=headers).status_code == 403
    assert store.get_job(conn, 1).status == "queued"


@pytest.mark.unit
def test_plain_form_post_with_origin_null_needs_same_origin_fetch_metadata(client, conn):
    """Referrer-Policy: no-referrer makes Chrome send ``Origin: null`` on same-origin form posts."""
    ok = client.post("/jobs", data={"kind": "scan"}, headers={"Origin": "null", "Sec-Fetch-Site": "same-origin"})
    assert ok.status_code == 303
    client.app.state.jobs_last_enqueue = None
    for headers in ({"Origin": "null", "Sec-Fetch-Site": "cross-site"}, {"Origin": "null", "Sec-Fetch-Site": "none"},
                    {"Origin": "null"}):
        assert client.post("/jobs", data={"kind": "scan"}, headers=headers).status_code == 403
    assert len(store.list_jobs(conn)) == 1


@pytest.mark.unit
def test_foreign_host_is_refused_by_the_middleware(app):
    c = TestClient(app, base_url="http://evil.example")
    assert c.post("/jobs", data={"kind": "scan"}, headers={"Origin": "http://evil.example"}).status_code == 400


@pytest.mark.unit
def test_same_origin_headers_and_header_free_clients_are_accepted(client):
    ok = {"Origin": "http://127.0.0.1", "Sec-Fetch-Site": "same-origin"}
    assert client.post("/jobs", data={"kind": "scan"}, headers=ok).status_code == 303
    client.app.state.jobs_last_enqueue = None
    assert client.post("/jobs", data={"kind": "scan"}).status_code == 303


@pytest.mark.unit
def test_rate_limit_one_enqueue_per_five_seconds(client, conn, clock):
    assert client.post("/jobs", data={"kind": "scan"}, headers=LOCAL).status_code == 303
    clock["now"] = NOW + timedelta(seconds=4)
    res = client.post("/jobs", data={"kind": "daily"}, headers=LOCAL)
    assert res.status_code == 429 and "One job every 5 seconds" in res.text
    assert len(store.list_jobs(conn)) == 1
    clock["now"] = NOW + timedelta(seconds=5)
    assert client.post("/jobs", data={"kind": "daily"}, headers=LOCAL).status_code == 303


@pytest.mark.unit
def test_a_rejected_form_does_not_use_up_the_rate_limit(client):
    assert client.post("/jobs", data={"kind": "nope"}, headers=LOCAL).status_code == 400
    assert client.post("/jobs", data={"kind": "scan"}, headers=LOCAL).status_code == 303


@pytest.mark.unit
def test_at_most_twenty_queued_jobs(client, conn, clock, paths):
    for _ in range(20):
        queue(conn, paths, "scan")
    res = client.post("/jobs", data={"kind": "scan"}, headers=LOCAL)
    assert res.status_code == 429 and "already holds 20 jobs" in res.text
    jm.cancel_queued(conn, 1)   # a slot frees up
    assert client.post("/jobs", data={"kind": "scan"}, headers=LOCAL).status_code == 303


# --- routes: cancel, pages ----------------------------------------------------------------------

@pytest.mark.unit
def test_cancel_a_queued_job(client, conn, paths):
    jid = queue(conn, paths)
    res = client.post(f"/jobs/{jid}/cancel", headers=LOCAL)
    assert res.status_code == 303 and res.headers["location"] == f"/jobs?cancelled={jid}"
    job = store.get_job(conn, jid)
    assert job.status == "cancelled" and job.finished_at
    assert f"Job #{jid} cancelled" in client.get(res.headers["location"]).text
    assert client.post(f"/jobs/{jid}/cancel", headers=LOCAL).status_code == 303   # idempotent


@pytest.mark.unit
def test_cancel_unknown_finished_or_foreign_running_job(client, conn, paths):
    assert client.post("/jobs/99/cancel", headers=LOCAL).status_code == 404
    assert client.post("/jobs/abc/cancel", headers=LOCAL).status_code == 404
    done = queue(conn, paths)
    store.claim_next_job(conn)
    store.update_job(conn, done, status="done")
    res = client.post(f"/jobs/{done}/cancel", headers=LOCAL)
    assert res.status_code == 409 and "nothing to cancel" in res.text
    running = queue(conn, paths)
    store.claim_next_job(conn)
    res = client.post(f"/jobs/{running}/cancel", headers=LOCAL)   # no worker owns it
    assert res.status_code == 409 and store.get_job(conn, running).status == "running"


@pytest.mark.unit
def test_job_detail_and_unknown_ids(client, conn, paths):
    jid = queue(conn, paths)
    page = client.get(f"/jobs/{jid}")
    assert page.status_code == 200 and "Job #1" in page.text and "NVDA on 2026-10-23" in page.text
    assert 'hx-get="/jobs/1/tail"' in page.text   # queued: the card polls
    for bad in ("99", "x", "-1", "1" * 30):
        assert client.get(f"/jobs/{bad}").status_code == 404
        assert client.get(f"/jobs/{bad}/tail").status_code == 404


@pytest.mark.unit
def test_tail_polls_until_the_job_is_finished(client, conn, paths):
    jid = queue(conn, paths)
    assert 'hx-trigger="every 2s"' in client.get(f"/jobs/{jid}/tail").text
    store.claim_next_job(conn)
    assert 'hx-trigger="every 2s"' in client.get(f"/jobs/{jid}/tail").text
    store.update_job(conn, jid, status="done")
    res = client.get(f"/jobs/{jid}/tail")
    assert 'hx-trigger' not in res.text and 'data-polling="no"' in res.text
    assert 'hx-trigger' not in client.get("/jobs/panel").text   # whole panel stops too


@pytest.mark.unit
def test_first_request_starts_one_worker(app, monkeypatch):
    started = []

    class Spy:
        def __init__(self, db, home):
            started.append((db, home))

        def start(self):
            started.append("start")

        def wake(self):
            started.append("wake")

    monkeypatch.setattr(job_routes, "AUTOSTART", True)
    monkeypatch.setattr(jm, "Worker", Spy)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        c.get("/jobs")
        c.get("/jobs/panel")
        c.post("/jobs", data={"kind": "scan"}, headers=LOCAL)
    assert started.count("start") == 1 and started.count("wake") == 1
    assert app.state.job_worker is not None


# --- log tail -----------------------------------------------------------------------------------

@pytest.mark.unit
def test_tail_is_escaped_in_html_and_strips_terminal_codes(client, conn, paths):
    jid = queue(conn, paths)
    store.claim_next_job(conn)   # the list and panel follow the running job
    log = jm.log_path(paths["home"], jid)
    log.parent.mkdir(parents=True)
    log.write_text('<script>alert(1)</script>\n\x1b[31mred\x1b[0m &amp; <img src=x onerror=1>\x07\x00\n')
    for url in (f"/jobs/{jid}/tail", f"/jobs/{jid}", "/jobs", "/jobs/panel"):
        text = client.get(url).text
        assert "<script>alert" not in text and "<img src=x" not in text, url
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in text and "red &amp;amp; &lt;img" in text, url
        assert "\x1b" not in text and "\x07" not in text


@pytest.mark.unit
def test_tail_reads_at_most_200_lines_and_64kb(tmp_path):
    log = tmp_path / "a.log"
    log.write_text("".join(f"line {i}\n" for i in range(1000)))
    lines, truncated = jm.read_tail(log)
    assert len(lines) == 200 and lines[-1] == "line 999" and lines[0] == "line 800" and truncated
    big = tmp_path / "b.log"
    big.write_text(("x" * 99 + "\n") * 5000)   # 500 KB
    lines, truncated = jm.read_tail(big)
    assert truncated and len(lines) <= 200 and sum(len(x) + 1 for x in lines) <= jm.TAIL_BYTES
    one = tmp_path / "c.log"
    one.write_text("y" * 500_000)   # a single huge line: cut to the byte budget
    lines, _ = jm.read_tail(one)
    assert len(lines) == 1 and len(lines[0]) <= jm.TAIL_BYTES
    short = tmp_path / "d.log"
    short.write_text("only\n")
    assert jm.read_tail(short) == (["only"], False)
    assert jm.read_tail(tmp_path / "missing.log") == ([], False)


@pytest.mark.unit
def test_tail_survives_invalid_utf8_and_refuses_symlinks(tmp_path):
    raw = tmp_path / "raw.log"
    raw.write_bytes(b"ok \xff\xfe bytes\n")
    assert jm.read_tail(raw)[0] == ["ok �� bytes"]
    link = tmp_path / "link.log"
    link.symlink_to(raw)
    assert jm.read_tail(link) == ([], False)


@pytest.mark.unit
def test_tail_path_never_comes_from_the_database(client, conn, paths, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP SECRET")
    jid = queue(conn, paths)
    store.update_job(conn, jid, log_path=str(secret))
    assert "TOP SECRET" not in client.get(f"/jobs/{jid}/tail").text


# --- worker -------------------------------------------------------------------------------------

@pytest.mark.unit
def test_worker_runs_a_job_to_done_and_logs_privately(paths, conn, child):
    jid = queue(conn, paths)
    assert worker_for(paths).tick(conn) == "ran"
    job = store.get_job(conn, jid)
    assert (job.status, job.error_category, job.pid) == ("done", None, None)
    assert job.started_at and job.finished_at
    log = jm.log_path(paths["home"], jid)
    assert "line one" in log.read_text() and "<b>bold</b>" in log.read_text()
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    assert stat.S_IMODE(log.parent.stat().st_mode) == 0o700
    assert worker_for(paths).tick(conn) == "idle"


@pytest.mark.unit
def test_failed_exit_codes_map_to_fixed_categories(paths, conn, child):
    for mode, category in (("fail", "exit_nonzero"), ("lock3", "lock_held")):
        child["value"] = mode
        jid = queue(conn, paths)
        worker_for(paths).tick(conn)
        job = store.get_job(conn, jid)
        assert (job.status, job.error_category) == ("failed", category)


@pytest.mark.unit
def test_spawn_failure_marks_the_job_failed(paths, conn, monkeypatch):
    monkeypatch.setattr(jm, "build_command", lambda job: (["/definitely/not/a/binary"], dict(os.environ)))
    jid = queue(conn, paths)
    worker_for(paths).tick(conn)
    assert (store.get_job(conn, jid).status, store.get_job(conn, jid).error_category) == ("failed", "spawn_failed")


@pytest.mark.unit
def test_jobs_run_oldest_first_one_at_a_time(paths, conn, child):
    first, second = queue(conn, paths), queue(conn, paths)
    worker = worker_for(paths)
    worker.tick(conn)
    assert store.get_job(conn, first).status == "done" and store.get_job(conn, second).status == "queued"
    worker.tick(conn)
    assert store.get_job(conn, second).status == "done"


@pytest.mark.unit
def test_lock_held_keeps_the_job_queued_and_retries_every_30_seconds(paths, conn, child):
    clock = {"t": 1000.0}
    worker = worker_for(paths, monotonic=lambda: clock["t"])
    jid = queue(conn, paths)
    with run_lock(paths["home"]):
        assert worker.tick(conn) == "lock_held"
        job = store.get_job(conn, jid)
        assert job.status == "queued" and job.started_at is None and job.pid is None
        clock["t"] += 29
        assert worker.tick(conn) == "waiting"
        clock["t"] += 2   # past 30 s, lock still held
        assert worker.tick(conn) == "lock_held"
    clock["t"] += 31
    assert worker.tick(conn) == "ran"
    assert store.get_job(conn, jid).status == "done"


@pytest.mark.unit
def test_enqueue_wakes_a_waiting_worker_without_waiting_for_the_retry(paths, conn, child):
    worker = worker_for(paths)
    jid = queue(conn, paths)
    with run_lock(paths["home"]):
        assert worker.tick(conn) == "lock_held"
    worker.wake()
    assert worker.tick(conn) == "ran" and store.get_job(conn, jid).status == "done"


@pytest.mark.unit
def test_analysis_holds_the_run_lock_but_scan_and_daily_leave_it_to_the_cli(paths, conn, child):
    child["value"] = "lockprobe"
    analysis, scan_job = queue(conn, paths), queue(conn, paths, "scan")
    worker = worker_for(paths)
    worker.tick(conn)
    worker.tick(conn)
    assert "lock: held" in jm.log_path(paths["home"], analysis).read_text()
    assert "lock: free" in jm.log_path(paths["home"], scan_job).read_text()
    with run_lock(paths["home"]):   # and the lock is released after the job
        pass


@pytest.mark.unit
def test_a_job_cancelled_before_the_claim_is_skipped(paths, conn, child):
    gone_job, kept = queue(conn, paths), queue(conn, paths)
    jm.cancel_queued(conn, gone_job)
    worker_for(paths).tick(conn)
    assert store.get_job(conn, gone_job).status == "cancelled" and store.get_job(conn, kept).status == "done"


def _start(worker):
    worker.poll = 0.05
    worker.start()
    return worker


@pytest.fixture
def running_worker(paths, child, app):
    workers = []

    def make(**kw):
        w = _start(worker_for(paths, **kw))
        workers.append(w)
        app.state.job_worker = w
        return w

    yield make
    for w in workers:
        w.stop()


def _grandchild(paths):
    pid_file = paths["root"] / "grandchild.pid"
    return int(wait_for(lambda: pid_file.exists() and pid_file.read_text().strip()))


@pytest.mark.unit
def test_cancel_running_job_kills_the_child_and_its_grandchild(paths, conn, child, client, running_worker):
    child["value"] = "hang"
    running_worker()
    jid = queue(conn, paths)
    client.app.state.job_worker.wake()
    wait_for(lambda: store.get_job(conn, jid).status == "running")
    grand = _grandchild(paths)
    leader = store.get_job(conn, jid).pid
    assert not gone(grand) and not gone(leader)
    res = client.post(f"/jobs/{jid}/cancel", headers=LOCAL)
    assert res.status_code == 303 and res.headers["location"] == f"/jobs?stopping={jid}"
    wait_for(lambda: store.get_job(conn, jid).status == "cancelled")
    wait_for(lambda: gone(grand) and gone(leader))
    job = store.get_job(conn, jid)
    assert job.finished_at and job.error_category is None


@pytest.mark.unit
def test_cancel_escalates_to_sigkill_for_a_child_that_ignores_sigterm(paths, conn, child, client, running_worker):
    child["value"] = "stubborn"
    running_worker(grace=0.3)
    jid = queue(conn, paths)
    client.app.state.job_worker.wake()
    wait_for(lambda: store.get_job(conn, jid).status == "running")
    grand = _grandchild(paths)
    client.post(f"/jobs/{jid}/cancel", headers=LOCAL)
    wait_for(lambda: store.get_job(conn, jid).status == "cancelled")
    wait_for(lambda: gone(grand) and gone(store.get_job(conn, jid).pid or grand))


@pytest.mark.unit
def test_worker_keeps_going_after_a_cancelled_job(paths, conn, child, client, running_worker):
    child["value"] = "hang"
    running_worker()
    first = queue(conn, paths)
    client.app.state.job_worker.wake()
    wait_for(lambda: store.get_job(conn, first).status == "running")
    child["value"] = "ok"
    second = queue(conn, paths)
    client.post(f"/jobs/{first}/cancel", headers=LOCAL)
    wait_for(lambda: store.get_job(conn, second).status == "done")
    assert store.get_job(conn, first).status == "cancelled"


@pytest.mark.unit
def test_timeout_kills_the_group_and_fails_the_job(paths, conn, child):
    child["value"] = "hang"
    jid = queue(conn, paths)
    worker_for(paths, timeouts={"analysis": 1.0}).tick(conn)
    job = store.get_job(conn, jid)
    assert (job.status, job.error_category) == ("failed", "timeout")
    assert gone(_grandchild(paths))


@pytest.mark.unit
def test_stopping_the_worker_fails_the_running_job_and_kills_its_group(paths, conn, child, running_worker):
    child["value"] = "hang"
    worker = running_worker()
    jid = queue(conn, paths)
    worker.wake()
    wait_for(lambda: store.get_job(conn, jid).status == "running")
    grand = _grandchild(paths)
    worker.stop()
    job = store.get_job(conn, jid)
    assert (job.status, job.error_category) == ("failed", "shutdown")
    wait_for(lambda: gone(grand))


@pytest.mark.unit
def test_orphaned_running_jobs_are_failed_when_the_worker_starts(paths, conn, child):
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    alive = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        gone_job, live_job, mine, nopid = (queue(conn, paths) for _ in range(4))
        for _ in range(4):
            store.claim_next_job(conn)
        store.update_job(conn, gone_job, pid=dead.pid)
        store.update_job(conn, live_job, pid=alive.pid)
        store.update_job(conn, mine, pid=os.getpid())   # a previous dashboard that had our pid
        queued = queue(conn, paths)
        worker = worker_for(paths)
        worker.poll = 5.0
        worker.start()
        worker.stop()
        for jid in (gone_job, mine, nopid):
            job = store.get_job(conn, jid)
            assert (job.status, job.error_category) == ("failed", "orphaned"), jid
        assert store.get_job(conn, live_job).status == "running"   # its process is still there
        assert store.get_job(conn, queued).status in ("queued", "done")
    finally:
        alive.kill()
        alive.wait()


@pytest.mark.unit
def test_worker_survives_a_broken_tick(paths, conn, child, monkeypatch):
    worker = worker_for(paths)
    calls = {"n": 0}
    real = worker._tick

    def flaky(c):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return real(c)

    monkeypatch.setattr(worker, "_tick", flaky)
    jid = queue(conn, paths)
    _start(worker)
    try:
        wait_for(lambda: store.get_job(conn, jid).status == "done", timeout=20)
    finally:
        worker.stop()


@pytest.mark.unit
def test_run_link_is_filled_from_the_run_the_child_created(paths, conn, child):
    jid = queue(conn, paths)
    worker = worker_for(paths)
    real_supervise = worker._supervise

    def supervise(job, proc):
        out = real_supervise(job, proc)
        store.start_run(store.connect(paths["db"]), "analysis", "dashboard")
        return out

    worker._supervise = supervise
    worker.tick(conn)
    assert store.get_job(conn, jid).run_id == 1


@pytest.mark.unit
def test_panel_follows_the_running_job_and_lists_every_column(client, conn, paths):
    jid = queue(conn, paths)
    waiting = client.get("/jobs/panel").text
    assert "Waiting for the run lock" in waiting and 'data-status="queued"' in waiting
    assert f'action="/jobs/{jid}/cancel"' in waiting and 'aria-label="Job queue"' in waiting
    store.claim_next_job(conn)
    log = jm.log_path(client.app.state.fork_home, jid)
    log.parent.mkdir(parents=True)
    log.write_text("analyst started\n")
    running = client.get("/jobs/panel").text
    assert 'data-status="running"' in running and "analyst started" in running and "Stop" in running
    assert "Waiting for the run lock" not in running
    store.update_job(conn, jid, status="failed", error_category="timeout")
    done = client.get("/jobs/panel").text
    assert "timed out" in done and "analyst started" in done and 'hx-trigger' not in done
