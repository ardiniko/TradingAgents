"""T4.7: the /usage page: provider cards, X day table, role map, failure categories, cost hints."""

import os
import re
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from tradingagents.fork import store
from tradingagents.fork.config import load_fork_config
from tradingagents.fork.dashboard.app import create_app
from tradingagents.fork.dashboard.routes import usage as usage_mod
from tradingagents.fork.roles import DEFAULT_ROLE_MAP, ROLES, TOOL_ROLES

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)


def iso(days: float = 0, hours: float = 0) -> str:
    return (NOW - timedelta(days=days, hours=hours)).strftime("%Y-%m-%dT%H:%M:%S")


def role(provider, model, calls=1, failures=0, tin=100, tout=50, wall_ms=1000, fallback_from=None, by=None):
    entry = {"provider": provider, "model": model, "calls": calls, "failures": failures,
             "input_tokens": tin, "output_tokens": tout, "wall_ms": wall_ms}
    if fallback_from:
        entry["fallback_from"] = fallback_from
    if by:
        entry["by_provider"] = by
    return entry


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in list(os.environ):
        if name == "TRADINGAGENTS_FORK" or name.startswith("TRADINGAGENTS_ROLE_"):
            monkeypatch.delenv(name)


@pytest.fixture
def db(tmp_path):
    return tmp_path / "decisions.db"


@pytest.fixture
def client(db, tmp_path):
    app = create_app(db_path=db, fork_home=tmp_path / "home", results_dir=tmp_path / "r", now=lambda: NOW)
    return TestClient(app, base_url="http://127.0.0.1")


@pytest.fixture
def conn(db):
    c = store.connect(db)
    yield c
    c.close()


def run_at(conn, started, kind="analysis", status="ok", category=None):
    rid = store.start_run(conn, kind, "cli", started_at=started)
    store.finish_run(conn, rid, status, error_category=category, finished_at=started)
    return rid


def seed(conn):
    """Today: chatgpt x2 roles, an Opus PM that fell back to chatgpt, grok sentiment, and X data."""
    today = run_at(conn, iso(hours=2))
    store.add_role_calls(conn, today, {"roles": {
        "market_analyst": role("chatgpt", "gpt-6-luna", calls=4, tin=4000, tout=800, wall_ms=20_000),
        "trader": role("chatgpt", "gpt-6.1-sol", calls=2, failures=1, tin=2000, tout=400, wall_ms=10_000),
        "portfolio_manager": role("chatgpt", "gpt-6.1-sol", calls=1, tin=500, tout=100, wall_ms=3000,
                                  fallback_from="claude_code", by={
                                      "claude_code": {"model": "opus", "calls": 2, "failures": 2,
                                                      "input_tokens": 0, "output_tokens": 0, "wall_ms": 500},
                                      "chatgpt": {"model": "gpt-6.1-sol", "calls": 1, "failures": 0,
                                                  "input_tokens": 500, "output_tokens": 100, "wall_ms": 3000}}),
        "bull_researcher": role("claude_code", "opus", calls=3, tin=900, tout=300, wall_ms=9000),
        "sentiment_analyst": role("grok_build", "grok-4.7", calls=1, tin=20_000, tout=7_000, wall_ms=60_000),
    }}, ticker="NVDA")
    yesterday = run_at(conn, iso(days=1), kind="daily")
    store.add_role_calls(conn, yesterday, {"roles": {
        "market_analyst": role("chatgpt", "gpt-6-luna", calls=6, tin=6000, tout=1200, wall_ms=30_000),
        "bear_researcher": role("claude_code", "sonnet", calls=1, tin=100, tout=50, wall_ms=1000,
                                fallback_from="chatgpt", by={
                                    "chatgpt": {"model": "gpt-6-luna", "calls": 1, "failures": 1,
                                                "input_tokens": 0, "output_tokens": 0, "wall_ms": 100},
                                    "claude_code": {"model": "sonnet", "calls": 1, "failures": 0,
                                                    "input_tokens": 100, "output_tokens": 50, "wall_ms": 1000}}),
    }}, ticker="AAPL")
    # X fetches belong to the run's start day; the failed one carries a category
    store.add_x_payload(conn, ticker="NVDA", status="ok", run_id=today, trade_date="2026-10-26",
                        usage={"input_tokens": 40_000, "output_tokens": 6_000, "wall_ms": 90_000})
    store.add_x_payload(conn, ticker="AAPL", status="unavailable", reason="rate_limited", run_id=yesterday,
                        usage={"input_tokens": 1_000, "output_tokens": 0, "wall_ms": 5_000})
    store.add_x_payload(conn, ticker="MSFT", status="unavailable", reason="x_withheld", run_id=today)   # no usage: not tried
    scan_run = run_at(conn, iso(hours=3), kind="scan")
    store.add_scan(conn, {
        "generated_at": iso(hours=3), "top": 5, "degraded": True, "degraded_reasons": {"grok_x": "quota"},
        "sources": {"grok_x": {"status": "unavailable", "reason": "quota", "wall_ms": 207_000,
                               "usage": {"input_tokens": 100_000, "output_tokens": 53_000, "wall_ms": 207_000}}},
        "rows": []}, run_id=scan_run, usage=None)
    run_at(conn, iso(hours=5), kind="analysis", status="failed", category="timeout")
    return today


def card_metrics(html, provider):
    """{metric: text} of one provider card."""
    card = re.search(rf'<article class="pcard[^"]*" data-provider="{provider}">(.*?)</article>', html, re.S).group(1)
    return {m: re.sub(r"<[^>]+>", "", v).strip()
            for m, v in re.findall(r'data-metric="([\w-]+)">(.*?)</', card, re.S)}


# --- window validation ------------------------------------------------------------------------------

@pytest.mark.parametrize("raw", ["0", "91", "-3", "abc", "1.5", ""])
def test_days_outside_1_to_90_is_rejected_with_a_styled_error(client, raw):
    response = client.get("/usage", params={"days": raw})
    assert response.status_code == 422
    assert "days must be a whole number from 1 to 90" in response.text


@pytest.mark.parametrize("raw", ["1", "14", "90"])
def test_days_in_range_renders(client, raw):
    response = client.get("/usage", params={"days": raw})
    assert response.status_code == 200
    assert f"last {raw} days" in response.text


def test_default_window_is_14_days(client):
    assert "last 14 days (2026-10-13 to 2026-10-26)" in client.get("/usage").text


# --- empty state ------------------------------------------------------------------------------------

def test_empty_database_shows_empty_states_and_still_the_role_map(client):
    html = client.get("/usage").text
    assert "No usage recorded in this window" in html
    assert 'data-provider="chatgpt"' not in html
    assert "No X activity in this window" in html
    assert "No categorised failures" in html
    assert 'data-role="portfolio_manager"' in html
    assert "0%" in html   # the gauge still renders at zero


# --- provider cards ---------------------------------------------------------------------------------

def test_provider_cards_sum_calls_tokens_wall_failures_and_fallbacks(client, conn):
    seed(conn)
    html = client.get("/usage?days=14").text
    chatgpt = card_metrics(html, "chatgpt")
    # today 4+2+1, yesterday 6+1; the trader and the failed bear-researcher attempt
    assert chatgpt["calls"] == "14"
    assert chatgpt["failures"] == "2"
    assert chatgpt["tin"] == "12.5k" and chatgpt["tout"] == "2.5k"
    assert chatgpt["wall"] == "1m 03s"
    claude = card_metrics(html, "claude_code")
    assert claude["calls"] == "6"          # opus PM 2 (failed) + bull 3 + sonnet 1
    assert claude["failures"] == "2"
    grok = card_metrics(html, "grok_build")
    assert grok["calls"] == "1" and grok["tin"] == "20k"


def test_fallbacks_are_counted_into_and_out_of_each_provider(client, conn):
    seed(conn)
    html = client.get("/usage").text
    chatgpt, claude = card_metrics(html, "chatgpt"), card_metrics(html, "claude_code")
    # PM: claude -> chatgpt; bear researcher: chatgpt -> claude
    assert (chatgpt["fb-in"], chatgpt["fb-out"]) == ("1", "1")
    assert (claude["fb-in"], claude["fb-out"]) == ("1", "1")
    assert card_metrics(html, "grok_build")["fb-in"] == "0"


def test_grok_x_card_combines_fetches_and_scan_buzz(client, conn):
    seed(conn)
    x = card_metrics(client.get("/usage").text, "grok_x")
    assert x["calls"] == "3"               # 2 fetches with usage (the withheld one is not counted) + 1 buzz
    assert x["failures"] == "2"            # the rate-limited fetch and the unavailable buzz
    assert x["tin"] == "141k" and x["tout"] == "59k"
    assert x["wall"] == "5m 02s"


def test_sparkline_is_server_side_inline_svg_with_one_point_per_day(client, conn):
    seed(conn)
    html = client.get("/usage?days=14").text
    card = re.search(r'data-provider="chatgpt">(.*?)</article>', html, re.S).group(1)
    points = re.search(r'<polyline points="([^"]+)"', card).group(1).split()
    assert len(points) == 14
    assert re.findall(r"<script[^>]*>", html) == ['<script src="/static/vendor/htmx.min.js" defer>']
    assert "style=" not in html


def test_idle_provider_is_marked_idle_with_a_flat_sparkline(client, conn):
    run = run_at(conn, iso(hours=1))
    store.add_role_calls(conn, run, {"roles": {"market_analyst": role("chatgpt", "gpt-6-luna")}})
    html = client.get("/usage").text
    assert re.search(r'pcard tone-mute pcard-idle" data-provider="grok_build"', html)
    assert card_metrics(html, "grok_build")["calls"] == "0"


# --- windows and UTC grouping -----------------------------------------------------------------------

def test_runs_outside_the_window_are_excluded_and_a_longer_window_includes_them(client, conn):
    old = run_at(conn, iso(days=20))
    store.add_role_calls(conn, old, {"roles": {"market_analyst": role("chatgpt", "gpt-6-luna", calls=9)}})
    assert "No usage recorded in this window" in client.get("/usage?days=14").text
    assert card_metrics(client.get("/usage?days=30").text, "chatgpt")["calls"] == "9"


def test_days_group_by_the_run_start_day_in_utc(conn):
    late = run_at(conn, "2026-10-25T23:59:00")
    early = run_at(conn, "2026-10-26T00:01:00")
    store.add_role_calls(conn, late, {"roles": {"market_analyst": role("chatgpt", "gpt-6-luna", calls=2)}})
    store.add_role_calls(conn, early, {"roles": {"market_analyst": role("chatgpt", "gpt-6-luna", calls=5)}})
    view = usage_mod.usage_view(conn, NOW, 3)
    chatgpt = next(c for c in view["cards"] if c["key"] == "chatgpt")
    assert view["day_list"] == ["2026-10-24", "2026-10-25", "2026-10-26"]
    assert chatgpt["series"] == [0, 2, 5]


def test_window_days_helper_ends_today():
    days = usage_mod.window_days(NOW, 3)
    assert days == ["2026-10-24", "2026-10-25", "2026-10-26"]


# --- per-day X table --------------------------------------------------------------------------------

def test_x_day_table_rows_newest_first_with_failures(client, conn):
    seed(conn)
    html = client.get("/usage").text
    table = re.search(r'id="x-days".*?</section>', html, re.S).group(0)
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", table, re.S)[1:]
    cells = [[re.sub(r"<[^>]+>", "", c).strip() for c in re.findall(r"<td[^>]*>(.*?)</td>", r, re.S)] for r in rows]
    assert cells[0] == ["2026-10-26", "1", "1", "1", "140,000", "59,000", "4m 57s"]
    assert cells[1] == ["2026-10-25", "1", "0", "1", "1,000", "0", "5s"]


def test_x_fetch_role_rows_replace_x_payload_usage_on_the_same_day(conn):
    run = run_at(conn, iso(hours=2))
    store.add_role_calls(conn, run, {"roles": {"x_fetch": role("grok_build", "grok-4.7", calls=1, tin=500, tout=50)}})
    store.add_x_payload(conn, ticker="NVDA", status="ok", run_id=run,
                        usage={"input_tokens": 500, "output_tokens": 50, "wall_ms": 1000})
    view = usage_mod.usage_view(conn, NOW, 14)
    cards = {c["key"]: c for c in view["cards"]}
    assert cards["grok_x"]["calls"] == 1          # not double counted
    assert cards["grok_build"]["calls"] == 0      # x_fetch role rows are not "grok_build" text calls


def test_scan_usage_column_wins_over_sources_usage(conn):
    run = run_at(conn, iso(hours=1), kind="scan")
    store.add_scan(conn, {"generated_at": iso(hours=1), "top": 5, "rows": [], "sources": {
        "grok_x": {"status": "ok", "usage": {"input_tokens": 1, "output_tokens": 1}}}},
        run_id=run, usage={"input_tokens": 700, "output_tokens": 300, "wall_ms": 4000})
    x = next(c for c in usage_mod.usage_view(conn, NOW, 14)["cards"] if c["key"] == "grok_x")
    assert (x["calls"], x["tin_raw"], x["tout_raw"], x["failures"]) == (1, 700, 300, 0)


def test_scan_that_skipped_x_is_not_a_call(conn):
    store.add_scan(conn, {"generated_at": iso(hours=1), "top": 5, "rows": [],
                          "sources": {"grok_x": {"status": "skipped", "reason": "x_disabled", "usage": {}}}})
    x = next(c for c in usage_mod.usage_view(conn, NOW, 14)["cards"] if c["key"] == "grok_x")
    assert x["calls"] == 0


# --- failures by category ---------------------------------------------------------------------------

def test_failures_by_category_lists_fetch_scan_and_run_reasons(client, conn):
    seed(conn)
    html = client.get("/usage").text
    table = re.search(r'id="failures".*?</section>', html, re.S).group(0)
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", table))
    assert "rate limited X fetch 1" in text
    assert "quota scan grok_x 1" in text
    assert "timeout run 1" in text
    assert "x withheld" not in text   # a withheld fetch never ran, so it is not a failure
    assert "3 failed provider calls" in text or "failed provider calls" in text


def test_untrusted_scan_reason_is_escaped(client, conn):
    store.add_scan(conn, {"generated_at": iso(hours=1), "top": 5, "rows": [],
                          "degraded_reasons": {"grok_x": "<script>alert(1)</script>"},
                          "sources": {"grok_x": {"status": "unavailable"}}})
    html = client.get("/usage").text
    assert "<script>alert(1)" not in html
    assert "&lt;script&gt;alert(1)" in html


# --- cost hints -------------------------------------------------------------------------------------

def test_cost_hints_count_todays_grok_tokens_and_opus_calls(client, conn):
    seed(conn)
    html = client.get("/usage").text
    # today: sentiment 27k + NVDA fetch 46k + scan buzz 153k = 226k of 600k
    assert 'data-metric="grok-today">226k<' in html
    assert 'data-metric="grok-pct">38%<' in html
    # today's Opus calls: PM 2 (the failed claude attempts) + bull researcher 3
    assert 'data-metric="opus-today">5<' in html
    assert "gauge tone-info" in html


def test_gauge_turns_warn_then_neg_as_the_estimate_is_exceeded(conn):
    run = run_at(conn, iso(hours=1))
    store.add_role_calls(conn, run, {"roles": {"sentiment_analyst": role("grok_build", "grok-4.7", tin=450_000, tout=0)}})
    assert usage_mod.usage_view(conn, NOW, 14)["cost"]["tone"] == "warn"
    store.add_role_calls(conn, run, {"roles": {"sentiment_analyst": role("grok_build", "grok-4.7", tin=300_000, tout=0)}})
    cost = usage_mod.usage_view(conn, NOW, 14)["cost"]
    assert (cost["tone"], cost["over"], cost["bar"], cost["pct"]) == ("neg", True, 100, 125)


def test_yesterdays_grok_tokens_do_not_count_toward_today(conn):
    run = run_at(conn, iso(days=1))
    store.add_role_calls(conn, run, {"roles": {"sentiment_analyst": role("grok_build", "grok-4.7", tin=500_000)}})
    assert usage_mod.usage_view(conn, NOW, 14)["cost"]["grok_tokens"] == 0


# --- role map ---------------------------------------------------------------------------------------

def test_role_map_matches_what_llm_for_resolves():
    env = {"TRADINGAGENTS_ROLE_TRADER": "claude_code:opus:high"}
    view = usage_mod.role_map_view({}, env)
    loaded = load_fork_config({}, {**env, "TRADINGAGENTS_FORK": "1"})
    assert [r["role"] for r in view["rows"]] == list(ROLES)
    for row in view["rows"]:
        spec = loaded.roles[row["role"]]
        assert (row["primary"]["provider"], row["primary"]["model"], row["primary"]["effort"]) == (
            spec.provider, spec.model, spec.effort)
        assert [(f["provider"], f["model"]) for f in row["fallbacks"]] == [(f.provider, f.model) for f in spec.fallback]


def test_default_map_has_no_overrides_and_marks_tool_roles():
    view = usage_mod.role_map_view({}, {})
    assert not any(r["overridden"] for r in view["rows"])
    assert {r["role"] for r in view["rows"] if r["tool"]} == set(TOOL_ROLES)
    assert view["enabled"] is False


def test_env_override_is_marked_and_fork_flag_reflected():
    view = usage_mod.role_map_view({}, {"TRADINGAGENTS_FORK": "1", "TRADINGAGENTS_ROLE_TRADER": "claude_code:opus:high"})
    trader = next(r for r in view["rows"] if r["role"] == "trader")
    assert view["enabled"] is True and trader["overridden"] is True
    assert (trader["primary"]["provider"], trader["primary"]["effort"]) == ("claude_code", "high")
    assert trader["fallbacks"][0]["provider"] == DEFAULT_ROLE_MAP["trader"].fallback[0].provider   # fallbacks kept


def test_config_fork_roles_overlay_applies():
    cfg = {"fork": {"roles": {"neutral_debator": "chatgpt:gpt-6.1-sol:low"}}}
    view = usage_mod.role_map_view(cfg, {})
    row = next(r for r in view["rows"] if r["role"] == "neutral_debator")
    assert view["enabled"] is True and row["overridden"]
    assert (row["primary"]["model"], row["primary"]["effort"]) == ("gpt-6.1-sol", "low")


def test_toolless_provider_on_a_tool_role_is_flagged_and_its_fallback_skipped():
    cfg = {"fork": {"roles": {"market_analyst": {"provider": "chatgpt", "model": "gpt-6-luna",
                                                 "fallback": ["grok_build:grok-4.7"]}}}}
    row = next(r for r in usage_mod.role_map_view(cfg, {})["rows"] if r["role"] == "market_analyst")
    assert row["fallbacks"][0]["skipped"] is True
    bad = next(r for r in usage_mod.role_map_view(
        {}, {"TRADINGAGENTS_ROLE_MARKET_ANALYST": "grok_build:grok-4.7"})["rows"] if r["role"] == "market_analyst")
    assert bad["primary"]["problem"] == "cannot call tools"


def test_malformed_override_shows_an_error_not_a_500(client, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_ROLE_TRADER", "nonsense")
    response = client.get("/usage")
    assert response.status_code == 200
    assert "invalid" in response.text and "provider:model[:effort]" in response.text
    monkeypatch.setenv("TRADINGAGENTS_ROLE_TRADER", "")
    monkeypatch.setenv("TRADINGAGENTS_ROLE_NOPE", "chatgpt:x")
    assert "unknown role" in client.get("/usage").text


def test_page_renders_role_rows_with_tool_badges(client, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_FORK", "1")
    html = client.get("/usage").text
    assert "fork on" in html
    market = re.search(r'data-role="market_analyst">(.*?)</tr>', html, re.S).group(1)
    assert "tools" in market and "gpt-6-luna" in market
    pm = re.search(r'data-role="portfolio_manager">(.*?)</tr>', html, re.S).group(1)
    assert "opus" in pm and "chatgpt:gpt-6.1-sol" in pm


def test_usage_nav_link_is_current(client):
    assert 'href="/usage" aria-current="page"' in client.get("/usage").text
