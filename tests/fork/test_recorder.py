"""T3.2: the recorder writes one analysis into the decision DB, and only with the fork on."""

from __future__ import annotations

import logging
import sqlite3

import pytest

from tradingagents.fork import recorder, store
from tradingagents.fork.sentiment import collect, retail
from tradingagents.fork.sentiment.schemas import XSentiment
from tradingagents.fork.usage import USAGE_KEY, UsageRecorder

NOW = "2026-10-25T10:00:00Z"
OK = {"status": "ok", "fetched_at": NOW}
DECISION = ("**Rating**: Overweight\n\n**Executive Summary**: Add on **dips**; margins hold.\n\n"
            "**Investment Thesis**: long.\n\n**Price Target**: 250\n\n**Time Horizon**: 3 months")
STATE = {"final_trade_decision": DECISION, "final_rating": "Overweight", "market_report": "m",
         "sentiment_report": "s", "news_report": "n", "fundamentals_report": "f", "degraded": []}


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "decisions.db"
    monkeypatch.setenv("TRADINGAGENTS_FORK_DB", str(path))
    monkeypatch.setenv("TRADINGAGENTS_FORK", "1")
    for name in ("TRADINGAGENTS_RUN_ID", "TRADINGAGENTS_RUN_TRIGGER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(recorder, "_asset_class", lambda ticker: "equity")
    collect._LAST.clear()
    return path


def context(withheld=False):
    x = XSentiment(status="ok", fetched_at=NOW, cashtag="$AAPL", score=0.4, themes=["buyback"],
                   usage={"input_tokens": 5, "wall_ms": 7})
    summary = retail.RetailSummary(
        symbol="AAPL", trade_date="2026-10-01",
        stocktwits=retail.StockTwitsPart(message_count=4, bullish=2, bearish=1, unlabeled=1, bullish_ratio=0.66,
                                         latest_ts=NOW, **OK),
        reddit=retail.RedditPart(mentions={"stocks": 3}, latest_ts="2026-10-24", **OK),
        apewisdom=retail.ApePart(ranked=True, rank=7, mentions=12, **OK))
    return collect.SocialContext("AAPL", "2026-10-01", "ok", x, summary)


def role_cache():
    usage = UsageRecorder()
    usage.record("portfolio_manager", "claude_code", "opus", ok=False, wall_ms=5)
    usage.record("portfolio_manager", "chatgpt", "gpt-6.1-sol", ok=True, wall_ms=9, input_tokens=100,
                 output_tokens=20, fallback_from="claude_code")
    usage.record("market_analyst", "chatgpt", "gpt-6-luna", ok=True, wall_ms=3, input_tokens=10, output_tokens=2)
    return {USAGE_KEY: usage}


def rows(path, sql, args=()):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def record(state=STATE, cache=None, **kw):
    return recorder.record_analysis({}, "AAPL", "2026-10-01", state, cache, **kw)


# --- pure helpers -----------------------------------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    (DECISION, "Add on dips; margins hold."),
    ("# Decision\n\n**Rating**: Buy\n\nBuy now, the setup is clean.\nmore", "Buy now, the setup is clean."),
    ("Rating: Hold", None),
    ("", None),
    (None, None),
])
def test_thesis_rule(text, expected):
    assert recorder.thesis_from(text) == expected


def test_thesis_is_capped_to_one_line():
    out = recorder.thesis_from("**Executive Summary**: " + "word " * 200)
    assert len(out) <= recorder.THESIS_MAX and out.endswith("…") and "\n" not in out


def test_inputs_hash_is_deterministic_and_input_sensitive():
    reports = {"market_report": "m", "news_report": "n"}
    a = recorder.inputs_hash("AAPL", "2026-10-01", reports, {"b": 1, "a": 2}, None)
    assert a == recorder.inputs_hash("AAPL", "2026-10-01", dict(reversed(list(reports.items()))), {"a": 2, "b": 1}, None)
    assert len(a) == 64
    assert a != recorder.inputs_hash("AAPL", "2026-10-02", reports, {"a": 2, "b": 1}, None)
    assert a != recorder.inputs_hash("AAPL", "2026-10-01", {**reports, "news_report": "x"}, {"a": 2, "b": 1}, None)
    assert a != recorder.inputs_hash("AAPL", "2026-10-01", reports, {"a": 3, "b": 1}, None)
    assert a != recorder.inputs_hash("AAPL", "2026-10-01", reports, {"a": 2, "b": 1}, {"r": 1})


# --- fork off ---------------------------------------------------------------------------------

def test_fork_off_never_opens_the_db(db, monkeypatch):
    monkeypatch.delenv("TRADINGAGENTS_FORK")
    monkeypatch.setenv("TRADINGAGENTS_FORK", "")

    def boom(*a, **k):
        raise AssertionError("the DB was opened with the fork off")

    monkeypatch.setattr(store, "connect", boom)
    monkeypatch.setattr(sqlite3, "connect", boom)
    assert record() is None
    assert not db.exists()


def test_no_final_decision_records_nothing(db):
    assert record({"final_trade_decision": ""}) is None
    assert not db.exists()


# --- fork on ----------------------------------------------------------------------------------

def test_one_analysis_fills_every_table(db, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_RUN_TRIGGER", "scan")
    collect._LAST[("AAPL", "2026-10-01")] = context()
    decision_id = record(cache=role_cache())

    (run,) = rows(db, "SELECT * FROM runs")
    assert (run["kind"], run["trigger"], run["status"]) == ("analysis", "scan", "ok")
    assert run["fork_version"] and run["upstream_version"] == "0.7.0" and run["finished_at"]
    (d,) = rows(db, "SELECT * FROM decisions")
    assert d["id"] == decision_id and d["run_id"] == run["id"]
    assert (d["ticker"], d["asset_class"], d["trade_date"], d["rating"]) == ("AAPL", "equity", "2026-10-01", "Overweight")
    assert d["thesis"] == "Add on dips; margins hold." and d["degraded_flags"] == "[]"
    assert len(d["inputs_hash"]) == 64 and d["role_map"] and "portfolio_manager" in d["role_map"]
    calls = rows(db, "SELECT * FROM role_calls ORDER BY role, provider")
    assert {(c["role"], c["provider"]) for c in calls} == {
        ("market_analyst", "chatgpt"), ("portfolio_manager", "chatgpt"), ("portfolio_manager", "claude_code")}
    assert all(c["decision_id"] == decision_id for c in calls)
    (x,) = rows(db, "SELECT * FROM x_payloads")
    assert (x["run_id"], x["status"], x["cashtag"]) == (run["id"], "ok", "$AAPL") and '"score": 0.4' in x["payload"]
    assert '"input_tokens": 5' in x["usage"]
    (r,) = rows(db, "SELECT * FROM retail_payloads")
    assert r["run_id"] == run["id"] and '"rank": 7' in r["payload"]
    assert collect.last_context("AAPL", "2026-10-01") is None    # consumed


def test_the_trigger_defaults_to_cli_and_rejects_unknown_values(db, monkeypatch):
    record()
    monkeypatch.setenv("TRADINGAGENTS_RUN_TRIGGER", "bogus")
    record()
    assert [r["trigger"] for r in rows(db, "SELECT trigger FROM runs ORDER BY id")] == ["cli", "cli"]


def test_degraded_state_marks_the_run_degraded(db):
    record({**STATE, "degraded": ["grok_unavailable"]})
    assert rows(db, "SELECT status FROM runs")[0]["status"] == "degraded"
    assert rows(db, "SELECT degraded_flags FROM decisions")[0]["degraded_flags"] == '["grok_unavailable"]'


def test_no_context_means_no_payload_rows(db):
    record()
    assert rows(db, "SELECT * FROM x_payloads") == [] and rows(db, "SELECT * FROM retail_payloads") == []


def test_a_skipped_x_still_leaves_an_audit_row(db):
    collect._LAST[("AAPL", "2026-10-01")] = collect.SocialContext("AAPL", "2026-10-01", "withheld", withheld=True)
    record()
    (x,) = rows(db, "SELECT * FROM x_payloads")
    assert x["status"] == "withheld" and x["payload"] is None
    assert rows(db, "SELECT * FROM retail_payloads") == []


def test_two_analyses_append_two_decisions(db):
    record()
    record()
    assert len(rows(db, "SELECT * FROM decisions")) == 2 and len(rows(db, "SELECT * FROM runs")) == 2
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn = sqlite3.connect(db)
        conn.execute("UPDATE decisions SET rating = 'Sell'")


# --- attach to a parent run -------------------------------------------------------------------

def test_run_id_attaches_to_the_parent_run(db, monkeypatch):
    conn = store.connect()
    parent = store.start_run(conn, "daily", "timer")
    conn.close()
    monkeypatch.setenv("TRADINGAGENTS_RUN_ID", str(parent))
    collect._LAST[("AAPL", "2026-10-01")] = context()
    record(cache=role_cache())

    assert [r["id"] for r in rows(db, "SELECT id FROM runs")] == [parent]
    run = rows(db, "SELECT * FROM runs")[0]
    assert run["kind"] == "daily" and run["status"] == "running"      # the parent job closes it
    assert rows(db, "SELECT run_id FROM decisions")[0]["run_id"] == parent
    assert {r["run_id"] for r in rows(db, "SELECT run_id FROM role_calls")} == {parent}
    assert rows(db, "SELECT run_id FROM x_payloads")[0]["run_id"] == parent
    assert rows(db, "SELECT run_id FROM retail_payloads")[0]["run_id"] == parent


def test_an_unknown_run_id_falls_back_to_a_new_run(db, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_RUN_ID", "999")
    record()
    assert len(rows(db, "SELECT * FROM runs")) == 1 and rows(db, "SELECT kind FROM runs")[0]["kind"] == "analysis"


# --- failure isolation ------------------------------------------------------------------------

def test_a_recorder_failure_never_raises_and_logs_only_a_category(db, monkeypatch, caplog):
    def boom(*a, **k):
        raise sqlite3.OperationalError("secret path /home/x/leak")

    monkeypatch.setattr(store, "add_decision", boom)
    with caplog.at_level(logging.WARNING):
        assert record() is None
    assert "db_error" in caplog.text and "secret" not in caplog.text and "leak" not in caplog.text
    (run,) = rows(db, "SELECT * FROM runs")
    assert (run["status"], run["error_category"]) == ("failed", "db_error")


def test_an_unopenable_db_does_not_raise(db, monkeypatch, caplog):
    monkeypatch.setattr(store, "connect", lambda *a, **k: (_ for _ in ()).throw(OSError("nope")))
    with caplog.at_level(logging.WARNING):
        assert record() is None
    assert "io_error" in caplog.text


# --- the sentiment node's accessor ------------------------------------------------------------

def test_for_node_remembers_its_context_only_with_the_fork_on(monkeypatch):
    collect._LAST.clear()
    monkeypatch.setattr(collect, "collect_social", lambda s, d, c=None: collect.SocialContext(s, d, "skipped"))
    monkeypatch.delenv("TRADINGAGENTS_FORK", raising=False)
    assert collect.for_node("aapl", "2026-10-01", {}) is None
    assert collect.last_context("AAPL", "2026-10-01") is None
    ctx = collect.for_node("aapl", "2026-10-01", {"fork": {"cashtags": {"AAPL": "$AAPL"}}})
    assert ctx is not None and collect.last_context("AAPL", "2026-10-01") is ctx
    assert collect.last_context("aapl", "2026-10-01", consume=True) is ctx
    assert collect.last_context("AAPL", "2026-10-01") is None
