"""T4.2: runs list, run detail and ticker history pages."""

import re
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from tradingagents.fork import store
from tradingagents.fork.dashboard.app import create_app
from tradingagents.fork.dashboard.routes import runs as runs_mod

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)
XSS = "<script>alert('pwn')</script>"
HASH = "a1b2c3d4e5f60718293a4b5c6d7e8f90"


def iso(delta: timedelta) -> str:
    return (NOW + delta).strftime("%Y-%m-%dT%H:%M:%S")


def role_spec(provider, model, effort=None, fallback=()):
    return {"provider": provider, "model": model, "effort": effort, "fallback": list(fallback)}


def seed_runs(db) -> dict:
    """Fake, public-ticker-only data covering fallbacks, degraded runs, failures and satellites."""
    ids = {}
    conn = store.connect(db)
    try:
        # an older analysis with settlements, for the ticker history
        old = store.start_run(conn, "analysis", "cli", started_at=iso(-timedelta(days=9)))
        d_old = store.add_decision(conn, run_id=old, ticker="NVDA", trade_date="2026-10-17", rating="Hold",
                                   thesis="Wait for the print.", asset_class="equity",
                                   decided_at=iso(-timedelta(days=9)))
        store.finish_run(conn, old, "ok", finished_at=iso(-timedelta(days=9) + timedelta(minutes=5)))
        store.add_settlement(conn, decision_id=d_old, horizon_days=1, ret=0.012, excess=0.004, hit=True,
                             bench_ticker="SPY", bench_ret=0.008)
        store.add_settlement(conn, decision_id=d_old, horizon_days=5, ret=-0.03, excess=-0.02, hit=False,
                             bench_ticker="SPY")
        mid = store.start_run(conn, "analysis", "dashboard", started_at=iso(-timedelta(days=5)))
        store.add_decision(conn, run_id=mid, ticker="NVDA", trade_date="2026-10-21", rating="Overweight",
                           thesis="Supply improves.", asset_class="equity", decided_at=iso(-timedelta(days=5)))
        store.add_decision(conn, run_id=mid, ticker="NVDA", trade_date="2026-10-21", rating="Sell", shadow=True,
                           thesis="Shadow contrarian call.", decided_at=iso(-timedelta(days=5, minutes=-1)))
        store.finish_run(conn, mid, "ok", finished_at=iso(-timedelta(days=5) + timedelta(minutes=6)))

        # the rich daily run: fallback, degraded decision, XSS text
        daily = store.start_run(conn, "daily", "timer", fork_version="0.2.13", upstream_version="0.7.0",
                                notes={"watchlist": "3 symbols", "skipped": XSS}, started_at=iso(-timedelta(hours=6)))
        ids["daily"] = daily
        roles = {"trader": role_spec("claude_code", "opus", "high", [role_spec("chatgpt", "gpt-5")]),
                 "research_manager": role_spec("chatgpt", "gpt-5", "medium")}
        d_nvda = store.add_decision(conn, run_id=daily, ticker="NVDA", trade_date="2026-10-26", rating="Buy",
                                    thesis=f"Demand outruns supply. {XSS}", asset_class="equity",
                                    inputs_hash=HASH, role_map=roles, decided_at=iso(-timedelta(hours=6)))
        store.add_decision(conn, run_id=daily, ticker="AAPL", trade_date="2026-10-26", rating="Hold",
                           thesis="Priced in.", degraded_flags=["x_unavailable", "retail_partial"],
                           decided_at=iso(-timedelta(hours=6)))
        store.add_role_calls(conn, daily, {"ticker": "NVDA", "roles": {
            "trader": {"provider": "chatgpt", "model": "gpt-5", "fallback_from": "claude_code",
                       "by_provider": {"claude_code": {"model": "opus", "calls": 1, "failures": 1, "input_tokens": 100,
                                                       "output_tokens": 0, "wall_ms": 900},
                                       "chatgpt": {"model": "gpt-5", "calls": 1, "failures": 0, "input_tokens": 12000,
                                                   "output_tokens": 800, "wall_ms": 64000}}},
            "research_manager": {"provider": "chatgpt", "model": "gpt-5", "calls": 2, "failures": 0,
                                 "input_tokens": 3000, "output_tokens": 1500, "wall_ms": 8000}}},
                             decision_id=d_nvda, ticker="NVDA")
        store.add_x_payload(conn, run_id=daily, ticker="NVDA", status="ok", cashtag="$NVDA", usage={"input": 900},
                            payload={"score": 0.62, "post_volume_trend": "rising", "themes": ["earnings", XSS],
                                     "warnings": ["pump"], "notable_posts": [
                                         {"url": "https://x.com/a/status/1", "author": "@a", "ts": "2026-10-26T09:00Z",
                                          "text": f"Strong quarter {XSS}"},
                                         {"url": "javascript:alert(1)", "author": "@b", "ts": "t", "text": "bad url"}]})
        store.add_x_payload(conn, run_id=daily, ticker="AAPL", status="unavailable", reason="quota_exceeded")
        store.add_x_payload(conn, run_id=daily, ticker="TSLA", status="withheld", reason="historical_date")
        store.add_retail_payload(conn, run_id=daily, ticker="NVDA", payload={
            "stocktwits": {"status": "ok", "message_count": 30, "bullish": 18, "bearish": 6, "bullish_ratio": 0.75},
            "reddit": {"status": "ok", "mentions": {"stocks": 4, "wsb": 9}, "top_titles": [f"Title {XSS}"]},
            "apewisdom": {"status": "ok", "ranked": True, "rank": 3, "mentions": 220, "mentions_delta": 40}})
        store.add_retail_payload(conn, run_id=daily, ticker="AAPL", payload={
            "stocktwits": {"status": "unavailable", "reason": "fetch_failed"}, "reddit": "garbage"})
        scan = store.add_scan(conn, {"top": 5, "degraded": True, "degraded_reasons": {"grok_x": "quota"},
                                     "sources": {"apewisdom": {}}, "rows": [{"symbol": "PLTR"}, {"symbol": "SOFI"}]},
                              run_id=daily, created_at=iso(-timedelta(hours=6)))
        ids["scan"] = scan
        store.add_digest(conn, day="2026-10-26", md_path="/x/digest.md", run_id=daily)
        job = store.enqueue_job(conn, "daily", {"source": "dashboard"})
        store.update_job(conn, job, status="running")
        store.update_job(conn, job, status="done", run_id=daily)
        store.finish_run(conn, daily, "degraded", finished_at=iso(-timedelta(hours=5, minutes=30)))

        failed = store.start_run(conn, "analysis", "dashboard", started_at=iso(-timedelta(hours=30)))
        store.finish_run(conn, failed, "failed", error_category="timeout",
                         finished_at=iso(-timedelta(hours=30) + timedelta(seconds=60)))
        ids["failed"] = failed
        ids["running"] = store.start_run(conn, "analysis", "dashboard", started_at=iso(-timedelta(minutes=3)))
        ids["empty"] = store.start_run(conn, "scan", "cli", started_at=iso(-timedelta(days=2)))
        store.finish_run(conn, ids["empty"], "ok", finished_at=iso(-timedelta(days=2) + timedelta(minutes=4)))
        ids["old"] = old
    finally:
        conn.close()
    return ids


@pytest.fixture
def env(tmp_path):
    db = tmp_path / "decisions.db"
    ids = seed_runs(db)
    app = create_app(db_path=db, fork_home=tmp_path / "home", results_dir=tmp_path / "r", now=lambda: NOW)
    return TestClient(app, base_url="http://127.0.0.1"), ids, db


@pytest.fixture
def client(env):
    return env[0]


# --- /runs ---------------------------------------------------------------------------------------

def test_runs_list_shows_every_run_with_status_duration_and_signals(client, env):
    ids = env[1]
    r = client.get("/runs")
    assert r.status_code == 200
    html = r.text
    assert 'aria-current="page">Runs' in html
    rows = re.findall(r'<tr data-run="(\d+)"', html)
    assert len(rows) == 6
    assert rows[0] == str(ids["running"])   # newest first
    daily_row = re.search(rf'<tr data-run="{ids["daily"]}">.*?</tr>', html, re.S).group(0)
    assert "degraded" in daily_row and "fallback" in daily_row and "30m" in daily_row
    assert ">2<" in daily_row.replace(" ", "")   # two decisions
    failed_row = re.search(rf'<tr data-run="{ids["failed"]}">.*?</tr>', html, re.S).group(0)
    assert "failed" in failed_row and "timeout" in failed_row and "60s" in failed_row
    assert "running" in re.search(rf'<tr data-run="{ids["running"]}">.*?</tr>', html, re.S).group(0)
    assert '/static/css/runs.css' in html


@pytest.mark.parametrize(("query", "count"), [
    ("kind=analysis", 4), ("kind=daily", 1), ("kind=scan", 1), ("status=failed", 1), ("status=running", 1),
    ("kind=analysis&status=ok", 2), ("kind=settle", 0), ("limit=3", 3),
])
def test_runs_filters_and_limit(client, query, count):
    html = client.get(f"/runs?{query}").text
    assert len(re.findall(r'<tr data-run="', html)) == count


def test_runs_empty_filter_result_has_empty_state(client):
    html = client.get("/runs?kind=settle").text
    assert "No runs match these filters" in html and "Clear filters" in html


@pytest.mark.parametrize("query", ["kind=bogus", "status=%3Cscript%3E", "limit=abc", "offset=1.5", "kind=daily'%20OR%201=1"])
def test_runs_bad_params_get_a_styled_400(client, query):
    r = client.get(f"/runs?{query}")
    assert r.status_code == 400
    assert "error-page" in r.text and "<script>" not in r.text


def test_runs_paging_caps_and_links(client):
    html = client.get("/runs?limit=4").text
    assert "1-4 of 6" in html
    assert 'id="next-page" href="/runs?limit=4&amp;offset=4"' in html
    assert 'id="prev-page"' not in html
    page2 = client.get("/runs?limit=4&offset=4").text
    assert "5-6 of 6" in page2 and 'id="prev-page" href="/runs?limit=4"' in page2
    assert 'id="next-page"' not in page2
    # caps and clamps: huge limit becomes MAX_LIMIT, negative values clamp, past-the-end is an empty page
    assert client.get("/runs?limit=99999").status_code == 200
    assert client.get("/runs?limit=0&offset=-5").status_code == 200
    assert "No runs" in client.get("/runs?offset=500").text


def test_runs_filters_survive_paging_links(client):
    html = client.get("/runs?kind=analysis&limit=2").text
    assert 'href="/runs?kind=analysis&amp;limit=2&amp;offset=2"' in html


def test_runs_empty_database(tmp_path):
    app = create_app(db_path=tmp_path / "e.db", fork_home=tmp_path, results_dir=tmp_path, now=lambda: NOW)
    r = TestClient(app, base_url="http://127.0.0.1").get("/runs")
    assert r.status_code == 200 and "No runs recorded" in r.text


# --- /runs/{id} ----------------------------------------------------------------------------------

def test_run_detail_header_decisions_and_role_map(client, env):
    ids = env[1]
    html = client.get(f"/runs/{ids['daily']}").text
    head = html[html.index('id="run-head"'):html.index('id="decisions"')]
    for needle in ("Run #", "daily", "timer", "degraded", "0.2.13", "0.7.0", "30m"):
        assert needle in head
    assert "NVDA" in html and "Buy" in html and "Hold" in html
    assert "#a1b2c3d4e5f6" in html and HASH not in html.replace(f'title="{HASH}"', "")
    assert "x_unavailable" in html and "retail_partial" in html
    # role map summarised per role, with the fallback chain
    assert "claude_code/opus" in html and "then chatgpt/gpt-5" in html and "research manager" in html
    assert 'href="/tickers/NVDA"' in html


def test_run_detail_role_calls_and_provider_totals(client, env):
    html = client.get(f"/runs/{env[1]['daily']}").text
    calls = html[html.index('id="role-calls"'):html.index('id="x-payloads"')]
    assert "provider-totals" in calls
    assert "claude_code" in calls and "chatgpt" in calls
    assert "12.0k" not in calls and "12k" in calls   # 12000 tokens in, compact
    assert "1m 04s" in calls   # 64000ms
    assert "rn-row-fb" in calls and "fallback_from" not in calls
    # claude_code failed once; chatgpt totals: 1 + 2 calls
    chat = re.search(r'<div class="rn-provider">\s*<div class="rn-provider-name">chatgpt.*?</div>\s*<div class="rn-provider-stats num">(.*?)</div>', calls, re.S).group(1)
    assert "3 calls" in chat and "0 failed" in chat and "15k in" in chat


def test_run_detail_x_and_retail_summaries(client, env):
    html = client.get(f"/runs/{env[1]['daily']}").text
    x = html[html.index('id="x-payloads"'):html.index('id="retail"')]
    assert "$NVDA" in x and "+0.62" in x and "rising" in x and "2 notable posts" in x
    assert "quota exceeded" in x and "historical date" in x and "unavailable" in x and "withheld" in x
    assert 'href="https://x.com/a/status/1" rel="noopener noreferrer nofollow"' in x
    assert "javascript:" not in html
    retail = html[html.index('id="retail"'):]
    assert "30 msgs" in retail and "75.0% bullish" in retail and "r/wsb 9" in retail and "rank 3" in retail
    assert "+40 in 24h" in retail and "fetch failed" in retail


def test_run_detail_linked_records(client, env):
    ids = env[1]
    html = client.get(f"/runs/{ids['daily']}").text
    assert f'href="/scans/{ids["scan"]}"' in html and "PLTR, SOFI" in html
    assert "Digest #1" in html and "2026-10-26" in html
    assert "Job #1" in html and "source=dashboard" in html


def test_run_detail_failed_run_shows_error_category(client, env):
    html = client.get(f"/runs/{env[1]['failed']}").text
    assert 'id="run-error"' in html and "timeout" in html
    assert "not recorded" in html and "This run recorded no decisions" in html
    assert "No role calls recorded" in html and "No X data" in html


def test_run_detail_running_run(client, env):
    html = client.get(f"/runs/{env[1]['running']}").text
    assert "still running" in html


@pytest.mark.parametrize("path", ["/runs/999999", "/runs/0", "/runs/abc", "/runs/-1", "/runs/99999999999999999999999",
                                  "/runs/1%27%20OR%201=1", "/runs/%E0%A5%A7"])
def test_unknown_run_is_a_styled_404(client, path):
    r = client.get(path)
    assert r.status_code == 404
    assert "Run not found" in r.text and "error-page" in r.text


def test_xss_in_db_text_is_escaped_everywhere(client, env):
    for path in (f"/runs/{env[1]['daily']}", "/tickers/NVDA"):
        html = client.get(path).text
        assert "<script>alert" not in html, path
        assert "&lt;script&gt;alert" in html, path
    html = client.get(f"/runs/{env[1]['daily']}").text
    x = html[html.index('id="x-payloads"'):html.index('id="retail"')]
    assert x.count("&lt;script&gt;") >= 2   # a theme and a notable post
    assert "&lt;script&gt;" in html[html.index('id="run-head"'):html.index('id="decisions"')]   # run notes
    assert "&lt;script&gt;" in html[html.index('id="retail"'):]   # reddit title


def test_malformed_payload_shapes_do_not_500(tmp_path):
    db = tmp_path / "m.db"
    conn = store.connect(db)
    run = store.start_run(conn, "analysis", "cli")
    conn.execute("INSERT INTO decisions (run_id, ticker, trade_date, decided_at, rating, degraded_flags, shadow, role_map) "
                 "VALUES (?, 'ZZZ', '2026-10-26', '2026-10-26T00:00:00', 'Weird', '\"oops\"', 0, "
                 "'{\"trader\": 5, \"qa\": {\"fallback\": \"x\"}}')", (run,))
    store.add_x_payload(conn, run_id=run, ticker="ZZZ", status="ok", payload={"score": "high", "notable_posts": "none",
                                                                          "themes": 4, "post_volume_trend": None})
    store.add_retail_payload(conn, run_id=run, ticker="ZZZ", payload={"stocktwits": [], "apewisdom": {"status": "ok"}})
    store.finish_run(conn, run, "ok")
    conn.commit()
    conn.close()
    client = TestClient(create_app(db_path=db, fork_home=tmp_path, results_dir=tmp_path, now=lambda: NOW), base_url="http://127.0.0.1")
    assert client.get(f"/runs/{run}").status_code == 200
    assert client.get("/runs").status_code == 200
    assert client.get("/tickers/ZZZ").status_code == 200


# --- /tickers/{symbol} ---------------------------------------------------------------------------

def test_ticker_header_timeline_and_history(client):
    html = client.get("/tickers/nvda").text
    head = html[html.index('id="ticker-head"'):html.index('id="timeline"')]
    assert "NVDA" in head and "equity" in head and "Buy" in head and "2026-10-26" in head
    assert 'href="/tickers/NVDA/detail"' in head
    timeline = html[html.index('id="timeline"'):html.index('id="history"')]
    assert "<svg" in timeline and "<script" not in timeline
    assert timeline.count("<circle") == 4   # old Hold, Overweight, shadow Sell, Buy
    assert "rn-shadow" in timeline and "rn-latest" in timeline
    assert 'aria-label="2026-10-26: Buy"' in timeline
    history = html[html.index('id="history"'):]
    dates = re.findall(r'<tr data-decision="\d+">\s*<td class="num">(\d{4}-\d{2}-\d{2})', history)
    assert dates == ["2026-10-26", "2026-10-21", "2026-10-21", "2026-10-17"]   # newest first
    assert "shadow" in history and 'href="/runs/' in history and "a1b2c3d4e5f6" in history


def test_ticker_settlement_chips_only_when_settlements_exist(client):
    nvda = client.get("/tickers/NVDA").text
    assert "Forward returns" in nvda
    assert "+1.2%" in nvda and "-3.0%" in nvda and "1d" in nvda and "5d" in nvda
    assert "vs SPY" in nvda
    aapl = client.get("/tickers/AAPL").text
    assert "Forward returns" not in aapl and "rn-chip" not in aapl.replace(".rn-chip", "")
    assert "x_unavailable" in aapl


def test_ticker_unknown_symbol_has_empty_state(client):
    r = client.get("/tickers/ASML")
    assert r.status_code == 200
    assert "No decisions for ASML" in r.text and 'id="timeline"' not in r.text
    assert 'href="/tickers/ASML/detail"' in r.text


@pytest.mark.parametrize("symbol", ["BTC-USD", "%5EGSPC", "EURUSD%3DX", "BRK.B"])
def test_ticker_accepts_url_encoded_market_symbols(client, symbol):
    assert client.get(f"/tickers/{symbol}").status_code == 200


@pytest.mark.parametrize("symbol", ["a%20b", "%3Cscript%3E", "WAYTOOLONGSYMBOLNAME", "x%27--", "%E0%A5%A7"])
def test_ticker_rejects_invalid_symbols_with_styled_404(client, symbol):
    r = client.get(f"/tickers/{symbol}")
    assert r.status_code == 404 and "error-page" in r.text and "<script>" not in r.text


def test_ticker_single_decision_timeline_is_centered(tmp_path):
    db = tmp_path / "s.db"
    conn = store.connect(db)
    run = store.start_run(conn, "analysis", "cli")
    store.add_decision(conn, run_id=run, ticker="AMD", trade_date="2026-10-26", rating="Underweight")
    conn.close()
    html = TestClient(create_app(db_path=db, fork_home=tmp_path, results_dir=tmp_path, now=lambda: NOW), base_url="http://127.0.0.1").get("/tickers/AMD").text
    assert html.count('<circle class="rn-marker') == 1 and "<polyline" not in html


# --- helpers -------------------------------------------------------------------------------------

def test_formatters():
    assert runs_mod.fmt_tokens(950) == "950" and runs_mod.fmt_tokens(1500) == "1.5k"
    assert runs_mod.fmt_tokens(15000) == "15k" and runs_mod.fmt_tokens(2_500_000) == "2.50M"
    assert runs_mod.fmt_tokens(None) == "0"
    assert runs_mod.fmt_ms(250) == "250ms" and runs_mod.fmt_ms(1500) == "1.5s" and runs_mod.fmt_ms(125000) == "2m 05s"
    assert runs_mod.fmt_pct(0.041) == "+4.1%" and runs_mod.fmt_pct(None) == "-" and runs_mod.fmt_pct(True) == "-"
    assert runs_mod.fmt_pct(float("nan")) == "-"
