"""T3.11: a standalone analysis run records the propagate start, not the record time."""

from __future__ import annotations

import sqlite3

import pytest

from tradingagents.fork import recorder, store
from tradingagents.fork.sentiment import collect

DECISION = "**Rating**: Hold\n\n**Executive Summary**: Wait.\n\n**Investment Thesis**: flat."
STATE = {"final_trade_decision": DECISION, "final_rating": "Hold", "degraded": []}
START = "2026-10-25T09:00:00"
RECORD = "2026-10-25T09:30:00"


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "decisions.db"
    monkeypatch.setenv("TRADINGAGENTS_FORK_DB", str(path))
    monkeypatch.setenv("TRADINGAGENTS_FORK", "1")
    for name in ("TRADINGAGENTS_RUN_ID", "TRADINGAGENTS_RUN_TRIGGER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(recorder, "_asset_class", lambda ticker: "equity")
    collect._LAST.clear()
    # Controlled clock: everything the store stamps "now" is the record time.
    monkeypatch.setattr(store.api, "now_iso", lambda: RECORD)
    return path


def q(path, sql):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql).fetchall()]
    finally:
        conn.close()


def test_standalone_run_uses_given_start(db):
    assert recorder.record_analysis({}, "AAPL", "2026-10-01", STATE, started_at=START)
    run = q(db, "SELECT started_at, finished_at FROM runs")[0]
    assert run["started_at"] == START
    assert run["finished_at"] == RECORD


def test_no_started_at_falls_back_to_now(db):
    recorder.record_analysis({}, "AAPL", "2026-10-01", STATE)
    assert q(db, "SELECT started_at FROM runs")[0]["started_at"] == RECORD


@pytest.mark.parametrize("bad", ["", "garbage", "2026-13-99T00:00:00", 12345])
def test_bad_started_at_falls_back_to_now(db, bad):
    assert recorder.record_analysis({}, "AAPL", "2026-10-01", STATE, started_at=bad)
    assert q(db, "SELECT started_at FROM runs")[0]["started_at"] == RECORD


def test_attached_run_keeps_parent_start(db, monkeypatch):
    conn = store.connect()
    run_id = store.start_run(conn, "daily", "timer", started_at="2026-10-25T08:00:00")
    conn.close()
    monkeypatch.setenv("TRADINGAGENTS_RUN_ID", str(run_id))
    recorder.record_analysis({}, "AAPL", "2026-10-01", STATE, started_at=START)
    runs = q(db, "SELECT id, started_at FROM runs")
    assert runs == [{"id": run_id, "started_at": "2026-10-25T08:00:00"}]


def test_decided_at_is_record_time(db):
    recorder.record_analysis({}, "AAPL", "2026-10-01", STATE, started_at=START)
    assert q(db, "SELECT decided_at FROM decisions")[0]["decided_at"] == RECORD


def test_fork_off_is_noop(db, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_FORK", "0")
    assert recorder.record_analysis({}, "AAPL", "2026-10-01", STATE, started_at=START) is None
