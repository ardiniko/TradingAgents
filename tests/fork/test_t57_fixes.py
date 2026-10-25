"""T5.7: accuracy attribution + pairing, shadow isolation in store reads, recorder order."""

from __future__ import annotations

import re
import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from tradingagents.fork import recorder, shadow, store
from tradingagents.fork.dashboard.app import create_app
from tradingagents.fork.dashboard.routes import accuracy as acc
from tradingagents.fork.scoring import is_hit
from tradingagents.fork.sentiment import collect

NOW = datetime(2026, 10, 25, 12, 0, 0, tzinfo=UTC)


@pytest.fixture
def db(tmp_path):
    return tmp_path / "decisions.db"


@pytest.fixture
def conn(db):
    c = store.connect(db)
    yield c
    c.close()


@pytest.fixture
def client(db, tmp_path):
    app = create_app(db_path=db, fork_home=tmp_path / "home", results_dir=tmp_path / "r", now=lambda: NOW)
    return TestClient(app, base_url="http://127.0.0.1")


def usage(role, *calls):
    """calls: (provider, model, n_calls, n_failures); the last one is the answering provider."""
    by = {p: {"model": m, "calls": c, "failures": f} for p, m, c, f in calls}
    last = calls[-1]
    entry = {"provider": last[0], "model": last[1], "by_provider": by}
    if len(calls) > 1:
        entry["fallback_from"] = calls[0][0]
    return {"roles": {role: entry}}


def settle(conn, did, rating, excess, horizon=5):
    store.add_settlement(conn, decision_id=did, horizon_days=horizon, close_at_decision=100.0, close_at_horizon=101.0,
                         ret=excess, bench_ticker="SPY", bench_ret=0.0, excess=excess, hit=is_hit(rating, excess),
                         settled_at="2026-10-02T00:00:00")


def decision(conn, run, *, ticker="NVDA", date="2026-08-03", rating="Buy", excess=0.02, shadow=False,
             role_map=None, calls=None, role=None, settled=True):
    did = store.add_decision(conn, run_id=run, ticker=ticker, trade_date=date, rating=rating, shadow=shadow,
                             asset_class="us_equity", role_map=role_map)
    if calls:
        store.add_role_calls(conn, run, usage(role or ("portfolio_manager_shadow" if shadow else "portfolio_manager"),
                                              *calls), decision_id=did, ticker=ticker)
    if settled:
        settle(conn, did, rating, excess)
    return did


def section(html, anchor):
    m = re.search(rf'<section[^>]*id="{anchor}".*?</section>', html, re.S)
    assert m, anchor
    return m.group(0)


def plain(fragment):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", fragment)).strip()


# --- 1. attribution ---------------------------------------------------------------------------

def test_fallback_answer_is_credited_to_the_fallback_provider(client, conn):
    run = store.start_run(conn, "analysis", "cli")
    role_map = {"portfolio_manager": {"provider": "claude_code", "model": "opus"}}   # configured, NOT the answerer
    decision(conn, run, role_map=role_map, calls=[("claude_code", "opus", 1, 1), ("chatgpt", "gpt-6.1-sol", 1, 0)])
    html = client.get("/accuracy").text
    frag = section(html, "by-provider")
    assert 'data-group="chatgpt:gpt-6.1-sol"' in frag
    assert "claude_code" not in frag


def test_no_role_calls_groups_as_unknown_not_role_map(client, conn):
    run = store.start_run(conn, "analysis", "cli")
    decision(conn, run, role_map={"portfolio_manager": {"provider": "claude_code", "model": "opus"}})
    frag = section(client.get("/accuracy").text, "by-provider")
    assert 'data-group="unknown"' in frag and "claude_code" not in frag


def test_attribution_falls_back_to_run_and_ticker_without_decision_id(client, conn):
    run = store.start_run(conn, "analysis", "cli")
    decision(conn, run, ticker="AMD")
    store.add_role_calls(conn, run, usage("portfolio_manager", ("grok_build", "grok-4.7", 2, 0)), ticker="AMD")
    assert 'data-group="grok_build:grok-4.7"' in section(client.get("/accuracy").text, "by-provider")


# --- 2. paired A/B ----------------------------------------------------------------------------

def pair(conn, i, *, main_rating="Buy", shadow_rating="Buy", main_excess=0.03, shadow_excess=0.01):
    run = store.start_run(conn, "analysis", "cli")
    date = f"2026-08-{1 + i % 28:02d}"
    decision(conn, run, ticker=f"T{i}", date=date, rating=main_rating, excess=main_excess,
             calls=[("chatgpt", "gpt", 1, 0)])
    decision(conn, run, ticker=f"T{i}", date=date, rating=shadow_rating, excess=shadow_excess, shadow=True,
             calls=[("claude_code", "opus", 1, 0)])


def test_ab_uses_pairs_only_and_reports_the_four_numbers(client, conn):
    pair(conn, 0)                                                             # agree, both hit
    pair(conn, 1, shadow_rating="Sell", shadow_excess=-0.02, main_excess=0.05)   # disagree; shadow hits too
    pair(conn, 2, shadow_rating="Hold", shadow_excess=0.2)                    # disagree; shadow misses
    run = store.start_run(conn, "analysis", "cli")                            # unpaired rows on both sides
    decision(conn, run, ticker="LONELY", excess=0.9)
    decision(conn, store.start_run(conn, "analysis", "cli"), ticker="SOLO", shadow=True, excess=-0.9,
             calls=[("claude_code", "opus", 1, 0)])
    run2 = store.start_run(conn, "analysis", "cli")                           # shadow paired but unsettled main
    decision(conn, run2, ticker="HALF", settled=False)
    decision(conn, run2, ticker="HALF", shadow=True, excess=0.4)
    view = acc.accuracy_view(conn, 5)["ab"]
    assert view["n"] == 3 and view["weak"] is True
    assert view["agree"] == 1 and view["agree_text"] == "33.3%"
    assert view["main_hit"] == "100.0%" and view["shadow_hit"] == "66.7%"
    assert view["diff"] == pytest.approx(((0.03 - 0.01) + (0.05 + 0.02) + (0.03 - 0.2)) / 3)
    ab = plain(section(client.get("/accuracy").text, "ab"))
    assert "3 paired decisions" in ab and "not significant" in ab and "33.3%" in ab


def test_ab_is_significant_from_twenty_pairs(client, conn):
    for i in range(20):
        pair(conn, i)
    view = acc.accuracy_view(conn, 5)["ab"]
    assert view["n"] == 20 and view["weak"] is False and view["agree_text"] == "100.0%"
    html = client.get("/accuracy").text
    assert "20 paired decisions" in plain(section(html, "ab"))
    assert "not significant" not in plain(section(html, "ab"))


def test_ab_ignores_pairs_settled_at_another_horizon(conn):
    run = store.start_run(conn, "analysis", "cli")
    decision(conn, run)
    did = decision(conn, run, shadow=True, settled=False)
    settle(conn, did, "Buy", 0.01, horizon=1)
    assert acc.accuracy_view(conn, 5)["ab"]["n"] == 0


# --- 3. shadow out of main views --------------------------------------------------------------

def seed_run_with_shadow(conn):
    run = store.start_run(conn, "analysis", "cli")
    main = decision(conn, run, ticker="AAPL", settled=False)
    shad = decision(conn, run, ticker="AAPL", shadow=True, settled=False)
    return run, main, shad


def test_ticker_history_defaults_to_main_rows(conn):
    _, main, shad = seed_run_with_shadow(conn)
    assert [d.id for d in store.ticker_history(conn, "AAPL")] == [main]
    assert {d.id for d in store.ticker_history(conn, "aapl", include_shadow=True)} == {main, shad}


def test_run_detail_defaults_to_main_rows(conn):
    run, main, shad = seed_run_with_shadow(conn)
    detail = store.run_detail(conn, run)
    assert [d.id for d in detail.decisions] == [main] and detail.run.n_decisions == 1
    full = store.run_detail(conn, run, include_shadow=True)
    assert {d.id for d in full.decisions} == {main, shad} and full.run.n_decisions == 2


def test_recent_runs_counts_main_rows_by_default(conn):
    seed_run_with_shadow(conn)
    assert store.recent_runs(conn)[0].n_decisions == 1
    assert store.recent_runs(conn, include_shadow=True)[0].n_decisions == 2


def test_latest_decision_per_ticker_stays_main_only(conn):
    _, main, _ = seed_run_with_shadow(conn)
    assert [d.id for d in store.latest_decision_per_ticker(conn)] == [main]


def test_dashboard_pages_still_render_with_shadow_rows(client, conn):
    run, _, _ = seed_run_with_shadow(conn)
    for path in ("/", "/runs", f"/runs/{run}", "/tickers/AAPL", "/accuracy"):
        assert client.get(path).status_code == 200, path


# --- 4. recorder order ------------------------------------------------------------------------

STATE = {"final_trade_decision": "**Rating**: Buy\n\nGo long.", "final_rating": "Buy", "market_report": "m",
         "sentiment_report": "s", "news_report": "n", "fundamentals_report": "f", "degraded": []}


@pytest.fixture
def rdb(tmp_path, monkeypatch):
    path = tmp_path / "decisions.db"
    monkeypatch.setenv("TRADINGAGENTS_FORK_DB", str(path))
    monkeypatch.setenv("TRADINGAGENTS_FORK", "1")
    for name in ("TRADINGAGENTS_RUN_ID", "TRADINGAGENTS_RUN_TRIGGER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(recorder, "_asset_class", lambda ticker: "equity")
    collect._LAST.clear()
    return path


def rows(path, sql):
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in c.execute(sql).fetchall()]
    finally:
        c.close()


def context():
    x = SimpleNamespace(reason=None, cashtag="$AAPL", model_dump=lambda mode="json": {"score": 0.1})
    retail = SimpleNamespace(model_dump=lambda mode="json": {"rank": 3})
    return SimpleNamespace(x=x, retail=retail, x_status="ok")


@pytest.mark.parametrize("mode", ["raises", "sees_finished_run"])
def test_shadow_runs_after_payloads_and_finish_run(rdb, monkeypatch, mode):
    collect._LAST[("AAPL", "2026-10-01")] = context()
    seen = {}

    def fake(conn, store_, **kw):
        seen["status"] = conn.execute("SELECT status FROM runs WHERE id = ?", (kw["run_id"],)).fetchone()[0]
        seen["x"] = conn.execute("SELECT COUNT(*) FROM x_payloads").fetchone()[0]
        seen["retail"] = conn.execute("SELECT COUNT(*) FROM retail_payloads").fetchone()[0]
        if mode == "raises":
            raise RuntimeError("shadow exploded")

    monkeypatch.setattr(shadow, "record_shadow", fake)
    decision_id = recorder.record_analysis({}, "AAPL", "2026-10-01", STATE)
    assert decision_id is not None
    assert seen == {"status": "ok", "x": 1, "retail": 1}    # the shadow saw a finished run and written payloads
    (run,) = rows(rdb, "SELECT * FROM runs")
    assert run["status"] == "ok" and run["finished_at"]
    assert len(rows(rdb, "SELECT * FROM x_payloads")) == 1 and len(rows(rdb, "SELECT * FROM retail_payloads")) == 1
