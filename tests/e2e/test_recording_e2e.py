"""T3.2: a CLI analysis with the fork on lands in the decision DB, offline.

Same fakes as test_sentiment_e2e (scripted chatgpt model, fake claude/grok CLIs, canned X and
retail results); ``TRADINGAGENTS_FORK_DB`` points at a tmp file (also set by tests/e2e/conftest.py).
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from tests.e2e import fakes
from tests.e2e.test_sentiment_e2e import run_cli as _run_cli  # noqa: F401  (the fixture)
from tradingagents.agents.rating import run_rating

pytestmark = pytest.mark.e2e


@pytest.fixture
def run_cli(_run_cli, monkeypatch, tmp_path):   # noqa: F811
    monkeypatch.setenv("TRADINGAGENTS_RUN_TRIGGER", "dashboard")
    return _run_cli


def table(tmp_path, sql, args=()):
    conn = sqlite3.connect(tmp_path / "decisions.db")
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def test_a_cli_analysis_is_recorded_in_every_table(run_cli):
    result, state, _, tmp_path = run_cli()
    assert result.exit_code == 0, result.output

    (run,) = table(tmp_path, "SELECT * FROM runs")
    assert (run["kind"], run["trigger"], run["status"]) == ("analysis", "dashboard", "ok")
    assert run["fork_version"] and run["upstream_version"]

    (d,) = table(tmp_path, "SELECT * FROM decisions")
    rating = run_rating(state)
    assert (d["run_id"], d["ticker"], d["trade_date"], d["rating"]) == (run["id"], fakes.TICKER, fakes.TRADE_DATE, rating)
    saved = next((tmp_path / "results" / "reports").glob(f"{fakes.TICKER}_*"))
    assert rating in (saved / "complete_report.md").read_text(encoding="utf-8")   # the report says the same
    assert d["thesis"] and "\n" not in d["thesis"] and len(d["inputs_hash"]) == 64
    assert d["degraded_flags"] == "[]"
    role_map = json.loads(d["role_map"])
    assert role_map["portfolio_manager"]["provider"] == "claude_code"
    assert role_map["sentiment_analyst"]["provider"] == "grok_build"

    calls = table(tmp_path, "SELECT * FROM role_calls")
    assert {c["role"] for c in calls} >= {"portfolio_manager", "sentiment_analyst", "market_analyst"}
    assert {c["decision_id"] for c in calls} == {d["id"]} and {c["run_id"] for c in calls} == {run["id"]}
    pm = next(c for c in calls if c["role"] == "portfolio_manager")
    assert (pm["provider"], pm["input_tokens"], pm["output_tokens"]) == ("claude_code", 280, 80)

    (x,) = table(tmp_path, "SELECT * FROM x_payloads")
    assert (x["run_id"], x["status"], x["cashtag"]) == (run["id"], "ok", "$AAPL")
    assert json.loads(x["payload"])["score"] == 0.37
    (r,) = table(tmp_path, "SELECT * FROM retail_payloads")
    assert r["run_id"] == run["id"] and json.loads(r["payload"])["apewisdom"]["rank"] == 7


def test_the_x_outage_is_recorded_as_degraded(run_cli):
    result, _, _, tmp_path = run_cli(x_down=True)
    assert result.exit_code == 0, result.output

    assert table(tmp_path, "SELECT status FROM runs")[0]["status"] == "degraded"
    assert json.loads(table(tmp_path, "SELECT degraded_flags FROM decisions")[0]["degraded_flags"]) == ["grok_unavailable"]
    (x,) = table(tmp_path, "SELECT * FROM x_payloads")
    assert (x["status"], x["reason"]) == ("unavailable", "timeout")


def test_a_second_run_appends_and_the_log_stays_append_only(run_cli):
    first, _, _, tmp_path = run_cli()
    second, _, _, _ = run_cli()
    assert first.exit_code == 0 and second.exit_code == 0

    decisions = table(tmp_path, "SELECT * FROM decisions ORDER BY id")
    assert len(decisions) == 2 and len(table(tmp_path, "SELECT * FROM runs")) == 2
    assert decisions[0]["run_id"] != decisions[1]["run_id"]
    conn = sqlite3.connect(tmp_path / "decisions.db")
    try:
        for sql in ("UPDATE decisions SET rating = 'Sell'", "DELETE FROM decisions"):
            with pytest.raises(sqlite3.DatabaseError, match="append-only"):
                conn.execute(sql)
    finally:
        conn.close()
    assert len(table(tmp_path, "SELECT * FROM decisions")) == 2
