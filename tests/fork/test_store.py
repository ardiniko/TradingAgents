"""Decision-log store: migrations, append-only triggers, concurrency, typed API."""

import sqlite3
import threading
from datetime import UTC, datetime

import pytest

from tradingagents.fork import store
from tradingagents.fork.sentiment.schemas import XSentiment  # noqa: F401  (payload type the recorder stores)

USAGE = {
    "ticker": "NVDA",
    "trade_date": "2026-10-23",
    "roles": {
        "research_manager": {
            "provider": "claude", "model": "opus", "calls": 2, "failures": 1, "input_tokens": 300,
            "output_tokens": 40, "wall_ms": 900, "fallback_from": "chatgpt",
            "by_provider": {
                "chatgpt": {"model": "gpt-5", "calls": 0, "failures": 1, "input_tokens": 0, "output_tokens": 0,
                            "wall_ms": 100},
                "claude": {"model": "opus", "calls": 2, "failures": 0, "input_tokens": 300, "output_tokens": 40,
                           "wall_ms": 800},
            },
        },
        "trader": {"provider": "grok", "model": "grok-4", "calls": 1, "failures": 0, "input_tokens": 10,
                   "output_tokens": 5, "wall_ms": 50, "fallback_from": None,
                   "by_provider": {"grok": {"model": "grok-4", "calls": 1, "failures": 0, "input_tokens": 10,
                                            "output_tokens": 5, "wall_ms": 50}}},
    },
    "totals": {},
}


@pytest.fixture
def conn(tmp_path):
    c = store.connect(tmp_path / "decisions.db")
    yield c
    c.close()


def _decision(conn, run_id=None, **kw):
    run_id = run_id or store.start_run(conn, "analysis", "cli")
    base = {"run_id": run_id, "ticker": "NVDA", "trade_date": "2026-10-23", "rating": "Buy", "thesis": "<b>x</b>"}
    return store.add_decision(conn, **{**base, **kw})


def test_db_path_resolution(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_FORK_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("TRADINGAGENTS_FORK_DB", raising=False)
    assert store.db_path() == tmp_path / "home" / "decisions.db"
    monkeypatch.setenv("TRADINGAGENTS_FORK_DB", str(tmp_path / "x.db"))
    assert store.db_path() == tmp_path / "x.db"
    assert store.db_path(tmp_path / "arg.db") == tmp_path / "arg.db"


def test_connection_pragmas(conn):
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] >= 5000


def test_schema_tables_and_idempotent_migrations(tmp_path):
    path = tmp_path / "d.db"
    c = store.connect(path)
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"runs", "decisions", "role_calls", "x_payloads", "retail_payloads", "scans", "health_snapshots",
            "settlements", "jobs", "digests", "schema_version"} <= tables
    assert store.schema_version(c) == 1
    before = c.execute("SELECT * FROM schema_version").fetchall()
    assert store.migrate(c) == 1
    c.close()
    c2 = store.connect(path)   # reopen: still a no-op
    assert [tuple(r) for r in c2.execute("SELECT * FROM schema_version")] == [tuple(r) for r in before]
    c2.close()


def test_decisions_append_only(conn):
    did = _decision(conn)
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("UPDATE decisions SET rating = 'Sell' WHERE id = ?", (did,))
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("DELETE FROM decisions WHERE id = ?", (did,))
    assert store.ticker_history(conn, "NVDA")[0].rating == "Buy"


def test_settlements_append_only_and_unique(conn):
    did = _decision(conn)
    sid = store.add_settlement(conn, decision_id=did, horizon_days=5, ret=0.04, bench_ret=0.01, excess=0.03,
                               hit=True)
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("UPDATE settlements SET ret = 0 WHERE id = ?", (sid,))
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("DELETE FROM settlements WHERE id = ?", (sid,))
    with pytest.raises(sqlite3.IntegrityError):
        store.add_settlement(conn, decision_id=did, horizon_days=5)
    store.add_settlement(conn, decision_id=did, horizon_days=20)
    hist = store.ticker_history(conn, "nvda")
    assert [s.horizon_days for s in hist[0].settlements] == [5, 20]
    assert hist[0].settlements[0].hit is True


def test_other_tables_updatable_and_checks(conn):
    run = store.start_run(conn, "daily", "timer", fork_version="0.4.0", notes={"a": 1})
    assert store.recent_runs(conn)[0].status == "running"
    store.finish_run(conn, run, "degraded", error_category="grok_expired", notes={"b": 2})
    r = store.recent_runs(conn)[0]
    assert (r.status, r.error_category, r.notes, r.finished_at is not None) == ("degraded", "grok_expired",
                                                                              {"b": 2}, True)
    with pytest.raises(sqlite3.IntegrityError):
        store.start_run(conn, "bogus", "cli")
    with pytest.raises(sqlite3.IntegrityError):
        store.start_run(conn, "daily", "nobody")
    with pytest.raises(ValueError):
        store.finish_run(conn, run, "running")
    with pytest.raises(LookupError):
        store.finish_run(conn, 999, "ok")


def test_foreign_keys_enforced(conn):
    with pytest.raises(sqlite3.IntegrityError):
        store.add_decision(conn, run_id=404, ticker="X", trade_date="2026-01-01", rating="Hold")


def test_json_columns_validated_and_no_free_text_errors(conn):
    run = store.start_run(conn, "analysis", "cli")
    with pytest.raises(TypeError):
        store.add_x_payload(conn, ticker="A", status="ok", payload="raw cli stdout")
    with pytest.raises(TypeError):
        store.add_retail_payload(conn, ticker="A", payload=["no"])
    with pytest.raises(ValueError):
        store.add_x_payload(conn, ticker="A", status="unavailable", reason="stderr: token abc for me@x.com")
    with pytest.raises(ValueError):
        store.finish_run(conn, run, "failed", error_category="Traceback (most recent call last)")
    with pytest.raises(ValueError):
        store.add_decision(conn, run_id=run, ticker="A", trade_date="2026-01-01", rating="Buy",
                           degraded_flags=[float("nan")])
    with pytest.raises(TypeError):
        store.add_decision(conn, run_id=run, ticker="A", trade_date="2026-01-01", rating="Buy",
                           role_map={"x": object()})


def test_text_stored_as_is(conn):
    did = _decision(conn, thesis="<script>alert(1)</script> & \"q\"")
    assert store.ticker_history(conn, "NVDA")[0].thesis == "<script>alert(1)</script> & \"q\""
    assert did


def test_role_calls_from_usage(conn):
    run = store.start_run(conn, "analysis", "cli")
    did = _decision(conn, run)
    n = store.add_role_calls(conn, run, USAGE, decision_id=did, efforts={"trader": "low"})
    assert n == 3
    detail = store.run_detail(conn, run)
    by = {(c.role, c.provider): c for c in detail.role_calls}
    assert by[("research_manager", "chatgpt")].failures == 1 and by[("research_manager", "chatgpt")].fallback_from is None
    assert by[("research_manager", "claude")].fallback_from == "chatgpt"
    assert by[("research_manager", "claude")].input_tokens == 300
    assert by[("trader", "grok")].effort == "low" and by[("trader", "grok")].ticker == "NVDA"
    assert by[("trader", "grok")].decision_id == did


def test_payload_writes_and_run_detail(conn):
    run = store.start_run(conn, "analysis", "cli")
    store.add_x_payload(conn, run_id=run, ticker="NVDA", trade_date="2026-10-23", status="ok", cashtag="$NVDA",
                        payload={"score": 0.4}, usage={"input_tokens": 3})
    store.add_x_payload(conn, run_id=run, ticker="NVDA", status="unavailable", reason="not_logged_in")
    store.add_retail_payload(conn, run_id=run, ticker="NVDA", payload={"stocktwits": {"bull": 3}})
    scan_id = store.add_scan(conn, {"generated_at": "2026-10-23T08:00:00", "top": 5, "degraded": True,
                                    "degraded_reasons": {"grok_x": "timeout"}, "sources": {"apewisdom": {}},
                                    "rows": [{"symbol": "NVDA"}]}, run_id=run, md_path="a.md", json_path="a.json")
    store.add_digest(conn, day="2026-10-23", md_path="d.md", html_path="d.html", run_id=run)
    d = store.run_detail(conn, run)
    assert [p.status for p in d.x_payloads] == ["ok", "unavailable"]
    assert d.x_payloads[0].payload == {"score": 0.4} and d.x_payloads[1].reason == "not_logged_in"
    assert d.retail_payloads[0].payload == {"stocktwits": {"bull": 3}}
    assert d.scans[0].id == scan_id and d.scans[0].degraded is True and d.scans[0].items == [{"symbol": "NVDA"}]
    assert d.digests[0].html_path == "d.html"
    assert store.run_detail(conn, 12345) is None
    assert store.latest_scan(conn).id == scan_id
    assert store.latest_digest(conn).day == "2026-10-23"


def test_pydantic_payload_accepted(conn):
    from pydantic import BaseModel

    class P(BaseModel):
        a: int

    store.add_retail_payload(conn, ticker="A", payload=P(a=1))
    assert conn.execute("SELECT payload FROM retail_payloads").fetchone()[0] == '{"a": 1}'


def test_health_latest(conn):
    assert store.latest_health(conn) is None
    store.add_health_snapshot(conn, {"ok": True, "subs": 1}, taken_at="2026-10-23T07:00:00")
    store.add_health_snapshot(conn, {"ok": False}, taken_at="2026-10-23T08:00:00")
    latest = store.latest_health(conn)
    assert latest.ok is False and latest.payload == {"ok": False}


def test_recent_runs_and_latest_decision_per_ticker(conn):
    r1 = store.start_run(conn, "daily", "timer", started_at="2026-10-22T08:00:00")
    r2 = store.start_run(conn, "daily", "timer", started_at="2026-10-23T08:00:00")
    _decision(conn, r1, ticker="NVDA", rating="Hold", decided_at="2026-10-22T09:00:00")
    _decision(conn, r2, ticker="NVDA", rating="Buy", decided_at="2026-10-23T09:00:00")
    _decision(conn, r2, ticker="AAPL", rating="Sell", decided_at="2026-10-23T09:05:00")
    _decision(conn, r2, ticker="AAPL", rating="Buy", decided_at="2026-10-23T09:30:00", shadow=True)
    runs = store.recent_runs(conn, limit=1)
    assert [r.id for r in runs] == [r2] and runs[0].n_decisions == 2   # T5.7: main only
    assert store.recent_runs(conn, limit=1, include_shadow=True)[0].n_decisions == 3
    latest = {d.ticker: d.rating for d in store.latest_decision_per_ticker(conn)}
    assert latest == {"AAPL": "Sell", "NVDA": "Buy"}
    shadow = {d.ticker: d.rating for d in store.latest_decision_per_ticker(conn, include_shadow=True)}
    assert shadow["AAPL"] == "Buy"
    hist = store.ticker_history(conn, "NVDA")
    assert [d.rating for d in hist] == ["Buy", "Hold"]
    assert len(store.ticker_history(conn, "NVDA", limit=1)) == 1


def test_usage_by_day_provider(conn):
    old = store.start_run(conn, "analysis", "cli", started_at="2026-10-01T08:00:00")
    new = store.start_run(conn, "analysis", "cli", started_at="2026-10-23T08:00:00")
    store.add_role_calls(conn, old, USAGE)
    store.add_role_calls(conn, new, USAGE)
    store.add_role_calls(conn, new, USAGE)
    now = datetime(2026, 10, 24, tzinfo=UTC)
    rows = store.usage_by_day_provider(conn, days=7, now=now)
    got = {(r.day, r.provider): r for r in rows}
    assert set(got) == {("2026-10-23", "chatgpt"), ("2026-10-23", "claude"), ("2026-10-23", "grok")}
    assert got[("2026-10-23", "claude")].calls == 4 and got[("2026-10-23", "claude")].input_tokens == 600
    assert len(store.usage_by_day_provider(conn, days=30, now=now)) == 6


def test_unsettled_decisions(conn):
    a = _decision(conn, trade_date="2026-10-01")
    b = _decision(conn, trade_date="2026-10-20")
    c = _decision(conn, trade_date="2026-10-01", shadow=True)
    store.add_settlement(conn, decision_id=a, horizon_days=5)
    ids = [d.id for d in store.unsettled_decisions(conn, 5, as_of="2026-10-24")]
    assert ids == [c]            # a is settled, b's horizon hasn't elapsed
    assert [d.id for d in store.unsettled_decisions(conn, 20, as_of="2026-10-20")] == []
    assert [d.id for d in store.unsettled_decisions(conn, 5, as_of="2026-10-24", include_shadow=False)] == []
    assert {d.id for d in store.unsettled_decisions(conn, 5, as_of="2026-10-26")} == {b, c}
    assert {d.id for d in store.unsettled_decisions(conn, 20, as_of="2026-10-26")} == {a, c}


def test_job_lifecycle(conn):
    j1 = store.enqueue_job(conn, "analysis", {"ticker": "NVDA"})
    j2 = store.enqueue_job(conn, "scan")
    claimed = store.claim_next_job(conn, pid=42)
    assert (claimed.id, claimed.status, claimed.pid, claimed.params) == (j1, "running", 42, {"ticker": "NVDA"})
    assert claimed.started_at
    run = store.start_run(conn, "analysis", "dashboard")
    store.update_job(conn, j1, run_id=run, log_path="j1.log")
    done = store.update_job(conn, j1, status="done")
    assert done.finished_at and done.run_id == run and done.log_path == "j1.log"
    with pytest.raises(ValueError):
        store.update_job(conn, j1, status="running")
    cancelled = store.update_job(conn, j2, status="cancelled")
    assert cancelled.finished_at
    assert store.claim_next_job(conn) is None
    assert [j.id for j in store.jobs(conn)] == [j2, j1]
    assert [j.id for j in store.list_jobs(conn, status="done")] == [j1]
    with pytest.raises(ValueError):
        store.update_job(conn, j1, error_category="free text with spaces")
    with pytest.raises(LookupError):
        store.update_job(conn, 77, status="done")


def test_claim_next_job_atomic_across_connections(tmp_path):
    path = tmp_path / "jobs.db"
    seed = store.connect(path)
    total = 40
    for i in range(total):
        store.enqueue_job(seed, "analysis", {"i": i})
    claimed: list[int] = []
    lock = threading.Lock()
    barrier = threading.Barrier(4)

    def worker():
        c = store.connect(path)
        barrier.wait()
        while (job := store.claim_next_job(c)) is not None:
            with lock:
                claimed.append(job.id)
        c.close()

    threads = [threading.Thread(target=worker) for _ in range(4)]
    [t.start() for t in threads]
    [t.join(30) for t in threads]
    assert len(claimed) == total and len(set(claimed)) == total
    assert seed.execute("SELECT COUNT(*) FROM jobs WHERE status='running'").fetchone()[0] == total


def test_reader_during_write(tmp_path):
    path = tmp_path / "rw.db"
    writer = store.connect(path)
    reader = store.connect(path)
    run = store.start_run(writer, "daily", "timer")
    with store.transaction(writer):
        did = _decision(writer, run)
        # uncommitted write is invisible to, and does not block, the reader
        assert reader.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == 0
        assert store.recent_runs(reader)[0].id == run
    assert reader.execute("SELECT id FROM decisions").fetchone()[0] == did
    writer.close()
    reader.close()


def test_threaded_reader_and_writer(tmp_path):
    path = tmp_path / "rw2.db"
    w = store.connect(path)
    run = store.start_run(w, "daily", "timer")
    errors: list[Exception] = []
    stop = threading.Event()

    def read():
        r = store.connect(path)
        try:
            while not stop.is_set():
                store.latest_decision_per_ticker(r)
                store.recent_runs(r)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            r.close()

    t = threading.Thread(target=read)
    t.start()
    for i in range(100):
        _decision(w, run, ticker=f"T{i % 5}")
    stop.set()
    t.join(30)
    assert not errors
    assert len(store.latest_decision_per_ticker(w)) == 5
    w.close()
