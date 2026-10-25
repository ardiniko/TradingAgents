"""T4.6: price cache (prices.py) and the ticker deep-dive page + JSON endpoint. Fully offline."""

import json
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tradingagents.fork import store
from tradingagents.fork.dashboard import prices
from tradingagents.fork.dashboard.app import STATIC_DIR, create_app
from tradingagents.fork.dashboard.routes import ticker_detail

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)   # a Monday
XSS = "<script>alert('pwn')</script>"
START = date(2026, 3, 1)


def weekday_bars(start: date, end: date, base: float = 100.0) -> list[dict]:
    """Deterministic weekday-only bars (no weekends), a gentle drift with a wobble."""
    bars, day, i = [], start, 0
    while day <= end:
        if day.weekday() < 5:
            close = base + i * 0.3 + (i % 5) * 0.4
            bars.append({"time": day.isoformat(), "open": close - 0.5, "high": close + 1.0, "low": close - 1.2,
                         "close": close, "volume": 1_000_000 + i * 1000})
            i += 1
        day += timedelta(days=1)
    return bars


class Fetcher:
    """Counting stand-in for the network fetch."""

    def __init__(self, error: Exception | None = None, bars=None):
        self.calls: list[tuple] = []
        self.error = error
        self.bars = bars

    def __call__(self, symbol, start, end):
        self.calls.append((symbol, start, end))
        if self.error:
            raise self.error
        return weekday_bars(start, end) if self.bars is None else self.bars


# --- prices.py -----------------------------------------------------------------------------------

def test_ohlcv_fetches_then_serves_from_disk(tmp_path):
    fetch = Fetcher()
    first = prices.ohlcv("nvda", START, NOW.date(), cache_dir=tmp_path, now=NOW, fetch=fetch)
    assert first.ok and first.error is None and not first.cached and first.symbol == "NVDA"
    assert first.bars[0]["time"] == "2026-03-02" and first.bars[-1]["time"] == "2026-10-26"
    assert (tmp_path / "NVDA.json").is_file()
    second = prices.ohlcv("NVDA", START, NOW.date(), cache_dir=tmp_path, now=NOW + timedelta(minutes=30), fetch=fetch)
    assert second.cached and second.bars == first.bars and len(fetch.calls) == 1


def test_todays_bar_expires_after_one_hour(tmp_path):
    fetch = Fetcher()
    prices.ohlcv("NVDA", START, NOW.date(), cache_dir=tmp_path, now=NOW, fetch=fetch)
    prices.ohlcv("NVDA", START, NOW.date(), cache_dir=tmp_path, now=NOW + timedelta(minutes=59), fetch=fetch)
    assert len(fetch.calls) == 1
    prices.ohlcv("NVDA", START, NOW.date(), cache_dir=tmp_path, now=NOW + timedelta(hours=1, minutes=1), fetch=fetch)
    assert len(fetch.calls) == 2


def test_closed_sessions_are_cached_permanently(tmp_path):
    fetch = Fetcher()
    end = date(2026, 10, 20)
    prices.ohlcv("NVDA", START, end, cache_dir=tmp_path, now=NOW, fetch=fetch)   # fetched 6 days after `end`
    later = NOW + timedelta(days=400)
    again = prices.ohlcv("NVDA", START, end, cache_dir=tmp_path, now=later, fetch=fetch)
    assert again.cached and len(fetch.calls) == 1


def test_a_cache_fetched_the_same_day_as_end_is_not_permanent(tmp_path):
    fetch = Fetcher()
    end = NOW.date()
    prices.ohlcv("NVDA", START, end, cache_dir=tmp_path, now=NOW, fetch=fetch)
    prices.ohlcv("NVDA", START, end, cache_dir=tmp_path, now=NOW + timedelta(hours=2), fetch=fetch)
    assert len(fetch.calls) == 2


def test_wider_range_than_cached_refetches(tmp_path):
    fetch = Fetcher()
    prices.ohlcv("NVDA", date(2026, 6, 1), date(2026, 10, 1), cache_dir=tmp_path, now=NOW, fetch=fetch)
    prices.ohlcv("NVDA", date(2026, 3, 1), date(2026, 10, 1), cache_dir=tmp_path, now=NOW, fetch=fetch)
    assert len(fetch.calls) == 2


@pytest.mark.parametrize("error,category", [
    (prices.PriceError("no_data"), "no_data"),
    (RuntimeError("YFRateLimitError: Too Many Requests"), "rate_limited"),
    (ConnectionError("down"), "network"),
    (TimeoutError("slow"), "network"),
    (ValueError("bad"), "invalid_symbol"),
    (KeyError("boom"), "unavailable"),
])
def test_fetch_errors_become_an_empty_result_with_a_category(tmp_path, error, category):
    result = prices.ohlcv("NVDA", START, NOW.date(), cache_dir=tmp_path, now=NOW, fetch=Fetcher(error=error))
    assert (result.bars, result.error, result.ok) == ((), category, False)
    assert not (tmp_path / "NVDA.json").exists()


def test_empty_or_garbage_fetch_is_no_data(tmp_path):
    assert prices.ohlcv("NVDA", START, NOW.date(), cache_dir=tmp_path, now=NOW, fetch=Fetcher(bars=[])).error == "no_data"
    junk = [{"time": "nope", "open": 1, "high": 1, "low": 1, "close": 1}, "x", {"time": "2026-10-01", "close": float("nan")}]
    assert prices.ohlcv("NVDA", START, NOW.date(), cache_dir=tmp_path, now=NOW, fetch=Fetcher(bars=junk)).error == "no_data"


def test_failed_refetch_serves_the_stale_cache_with_the_error(tmp_path):
    prices.ohlcv("NVDA", START, NOW.date(), cache_dir=tmp_path, now=NOW, fetch=Fetcher())
    later = NOW + timedelta(hours=3)
    result = prices.ohlcv("NVDA", START, NOW.date(), cache_dir=tmp_path, now=later,
                          fetch=Fetcher(error=ConnectionError("down")))
    assert result.ok and result.stale and result.cached and result.error == "network"


def test_invalid_input_never_raises_or_touches_disk(tmp_path):
    for symbol in ("../etc/passwd", "", "a b", "x" * 40, "NV;DA"):
        assert prices.ohlcv(symbol, START, NOW.date(), cache_dir=tmp_path, fetch=Fetcher()).error == "invalid_symbol"
    assert prices.ohlcv("NVDA", "garbage", NOW.date(), cache_dir=tmp_path).error == "invalid_range"
    assert prices.ohlcv("NVDA", NOW.date(), START, cache_dir=tmp_path).error == "invalid_range"
    assert prices.ohlcv("NVDA", date(1990, 1, 1), NOW.date(), cache_dir=tmp_path).error == "invalid_range"
    assert list(tmp_path.iterdir()) == []


def test_corrupt_cache_is_a_miss_and_unwritable_dir_is_harmless(tmp_path):
    (tmp_path / "NVDA.json").write_text("{not json")
    fetch = Fetcher()
    assert prices.ohlcv("NVDA", START, NOW.date(), cache_dir=tmp_path, now=NOW, fetch=fetch).ok
    blocker = tmp_path / "file"
    blocker.write_text("x")
    result = prices.ohlcv("AMD", START, NOW.date(), cache_dir=blocker / "sub", now=NOW, fetch=fetch)
    assert result.ok and result.error is None


def test_symbols_with_odd_characters_get_distinct_safe_cache_files(tmp_path):
    a, b = prices.cache_path(tmp_path, "^GSPC"), prices.cache_path(tmp_path, "_GSPC")
    assert a != b and a.parent == tmp_path and "/" not in a.name and ".." not in a.name
    assert prices.cache_path(tmp_path, "btc-usd").name == "BTC-USD.json"


def test_clean_bars_enforces_shape():
    raw = [{"time": "2026-10-02T00:00:00", "open": 5, "high": 4, "low": 6, "close": 5.5, "volume": -3},
           {"time": "2026-10-01", "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 10},
           {"time": "2026-10-01", "open": 1, "high": 2, "low": 0.5, "close": 1.6, "volume": 10},
           {"time": "2026-10-03", "open": 0, "high": 1, "low": 1, "close": 1},
           {"time": "2026-10-04", "open": True, "high": 1, "low": 1, "close": 1}]
    bars = prices.clean_bars(raw)
    assert [b["time"] for b in bars] == ["2026-10-01", "2026-10-02"]
    assert bars[0]["close"] == 1.6                      # a duplicate day keeps the later row
    assert bars[1]["high"] == 5.5 and bars[1]["low"] == 5 and bars[1]["volume"] == 0   # envelope repaired


def test_write_cache_seeds_the_page_cache(tmp_path):
    prices.write_cache(tmp_path, "AAPL", weekday_bars(START, NOW.date()), START, NOW.date(), fetched_at=NOW)
    fetch = Fetcher()
    assert prices.ohlcv("AAPL", START, NOW.date(), cache_dir=tmp_path, now=NOW, fetch=fetch).cached
    assert fetch.calls == []


def test_sparkline_points_contract(tmp_path):
    fetch = Fetcher()
    pts = prices.sparkline_points("NVDA", 30, cache_dir=tmp_path, now=NOW, fetch=fetch)
    assert len(pts) == 30 and all(isinstance(p, float) for p in pts)
    assert pts == [b["close"] for b in weekday_bars(NOW.date() - timedelta(days=70), NOW.date())][-30:]
    assert prices.sparkline_points("NVDA", 5, cache_dir=tmp_path, now=NOW, fetch=fetch) == pts[-5:]
    assert prices.sparkline_points("BAD$", 30, cache_dir=tmp_path, now=NOW, fetch=fetch) == []
    assert prices.sparkline_points("ZZZ", 30, cache_dir=tmp_path, now=NOW,
                                   fetch=Fetcher(error=ConnectionError())) == []
    assert prices.sparkline_points("QQQ", 30, cache_dir=tmp_path, now=NOW, fetch=fetch, allow_fetch=False) == []
    assert len(fetch.calls) == 1   # the cache served the second NVDA call; allow_fetch=False made no call


# --- page and JSON ------------------------------------------------------------------------------------

def seed(db) -> dict:
    ids = {}
    conn = store.connect(db)
    try:
        run1 = store.start_run(conn, "analysis", "cli", started_at="2026-10-17T09:00:00")
        ids["d1"] = store.add_decision(conn, run_id=run1, ticker="NVDA", trade_date="2026-10-17", rating="Hold",
                                       thesis="Wait for the print.", asset_class="equity", decided_at="2026-10-17T09:30:00")
        store.add_settlement(conn, decision_id=ids["d1"], horizon_days=1, ret=0.012, excess=0.004, hit=True,
                             bench_ticker="SPY")
        store.finish_run(conn, run1, "ok", finished_at="2026-10-17T09:40:00")
        run2 = store.start_run(conn, "analysis", "cli", started_at="2026-10-21T09:00:00")
        store.add_decision(conn, run_id=run2, ticker="NVDA", trade_date="2026-10-21", rating="Sell", shadow=True,
                           thesis="Shadow call.", decided_at="2026-10-21T09:30:00")
        ids["d2"] = store.add_decision(conn, run_id=run2, ticker="NVDA", trade_date="2026-10-21", rating="Overweight",
                                       thesis="Supply improves.", decided_at="2026-10-21T09:31:00")
        run3 = store.start_run(conn, "daily", "timer", started_at="2026-10-26T06:00:00")
        roles = {"trader": {"provider": "claude_code", "model": "opus", "effort": "high",
                            "fallback": [{"provider": "chatgpt", "model": "gpt-5"}]},
                 "research_manager": {"provider": "chatgpt", "model": "gpt-5", "effort": "medium"}}
        # T4.9: the "Full report" link only shows for a resolvable report (a state log under <db dir>/results)
        run_dir = Path(db).parent / "results" / "NVDA" / "2026-10-26"
        run_dir.mkdir(parents=True)
        (run_dir / "full_states_log_2026-10-26.json").write_text(json.dumps({"final_trade_decision": "Buy"}))
        ids["d3"] = store.add_decision(conn, run_id=run3, ticker="NVDA", trade_date="2026-10-26", rating="Buy",
                                       thesis=f"Demand outruns supply. {XSS}", asset_class="equity",
                                       role_map=roles, decided_at="2026-10-26T06:30:00",
                                       report_path=str(run_dir))
        ids["run3"] = run3
        store.add_x_payload(conn, run_id=run3, ticker="NVDA", status="ok", cashtag="$NVDA",
                            fetched_at="2026-10-26T06:10:00", payload={
            "score": 0.62, "post_volume_trend": "rising", "themes": ["earnings", XSS, "javascript:alert(1)"],
            "notable_posts": [
                {"url": "https://x.com/a/status/1", "author": "@alpha", "ts": "2026-10-26T09:00Z", "text": f"Strong quarter {XSS}"},
                {"url": "javascript:alert(1)", "author": "@beta", "ts": "t", "text": "bad scheme"},
                {"url": "https://x.com/a b/<img src=x onerror=alert(1)>", "author": "@gamma", "ts": "t", "text": "spaces"},
                {"url": "//evil.example/x", "author": "@delta", "ts": "t", "text": "schemeless"}]})
        store.add_x_payload(conn, run_id=run1, ticker="NVDA", status="ok", fetched_at="2026-10-17T09:10:00",
                            payload={"score": -0.2, "post_volume_trend": "flat"})
        store.add_retail_payload(conn, run_id=run3, ticker="NVDA", payload={
            "stocktwits": {"status": "ok", "message_count": 30, "bullish": 18, "bearish": 6, "bullish_ratio": 0.75},
            "reddit": {"status": "ok", "mentions": {"stocks": 4, "wallstreetbets": 9}, "top_titles": [f"Title {XSS}"]},
            "apewisdom": {"status": "ok", "ranked": True, "rank": 3, "mentions": 220, "mentions_delta": 40}})
        store.add_decision(conn, run_id=run3, ticker="AAPL", trade_date="2026-10-26", rating="Hold", thesis="Priced in.",
                           decided_at="2026-10-26T06:31:00")
    finally:
        conn.close()
    return ids


@pytest.fixture
def env(tmp_path, monkeypatch):
    db, home = tmp_path / "decisions.db", tmp_path / "home"
    ids = seed(db)
    fetch = Fetcher()
    monkeypatch.setattr(prices, "fetch_bars", fetch)
    app = create_app(db_path=db, fork_home=home, results_dir=tmp_path / "results", now=lambda: NOW)
    return TestClient(app, base_url="http://127.0.0.1"), ids, fetch, home


def test_page_panels_and_header(env):
    client, ids, _, _ = env
    client.get("/tickers/nvda/ohlcv.json")   # T4.11: the page renders from the cache only; the JSON warms it
    res = client.get("/tickers/nvda/detail")
    assert res.status_code == 200
    html = res.text
    for anchor in ('id="td-head"', 'id="chart-panel"', 'id="roles"', 'id="x-sentiment"', 'id="retail"', 'id="history"'):
        assert anchor in html
    assert "<title>NVDA detail / TradingAgents</title>" in html
    assert re.search(r'id="td-last-close">[\d,]+\.\d\d<', html)
    assert re.search(r'id="td-change">[+-]\d+\.\d\d%<', html)
    assert "equity" in html and "Buy" in html


def test_chart_container_is_declarative_and_there_is_no_inline_script(env):
    client, _, _, _ = env
    html = client.get("/tickers/NVDA/detail").text
    assert 'data-src="/tickers/NVDA/ohlcv.json"' in html
    scripts = re.findall(r"<script\b[^>]*>", html)
    assert scripts and all(re.search(r"\bsrc=\"/static/", s) and "defer" in s for s in scripts)
    assert "/static/js/ticker.js" in html and "/static/vendor/lightweight-charts.standalone.production.js" in html
    assert not re.search(r"<script\b(?![^>]*\bsrc=)", html) and "<style" not in html and ' style="' not in html
    assert not re.search(r"\son(click|error|load)=", html)


def test_noscript_fallback_table_has_the_last_30_bars_newest_first(env):
    client, _, _, _ = env
    client.get("/tickers/NVDA/ohlcv.json")   # warm the cache (the page never fetches)
    html = client.get("/tickers/NVDA/detail").text
    table = html[html.index('id="td-fallback"'):]
    table = table[:table.index("</table>")]
    rows = re.findall(r"<tr><td class=\"num\">(\d{4}-\d\d-\d\d)</td>", table)
    assert len(rows) == 30 and rows[0] == "2026-10-26" and rows == sorted(rows, reverse=True)


def test_ohlcv_json_has_bars_and_markers(env):
    client, ids, fetch, _ = env
    body = client.get("/tickers/nvda/ohlcv.json").json()
    assert body["symbol"] == "NVDA" and body["error"] is None and body["state"] == "ok"
    assert len(body["bars"]) > 100 and {"time", "open", "high", "low", "close", "volume"} <= set(body["bars"][0])
    markers = body["markers"]
    assert [m["rating"] for m in markers] == ["Hold", "Overweight", "Buy"]     # shadow call is not plotted
    assert [m["tone"] for m in markers] == ["warn", "pos", "pos"]
    assert markers[0]["date"] == "2026-10-17" and markers[0]["time"] == "2026-10-16"   # Saturday -> Friday bar
    assert markers[2]["time"] == "2026-10-26" and markers[2]["decision_id"] == ids["d3"]
    assert all(m["time"] in {b["time"] for b in body["bars"]} for m in markers)
    assert len(fetch.calls) == 1   # the page + JSON share the disk cache


def test_page_then_json_hit_the_vendor_once(env):
    client, _, fetch, home = env
    client.get("/tickers/NVDA/detail")
    client.get("/tickers/NVDA/ohlcv.json")
    assert len(fetch.calls) == 1 and (home / "price_cache" / "NVDA.json").is_file()


def test_price_failure_is_a_panel_error_not_a_500(env, monkeypatch):
    client, _, _, _ = env
    monkeypatch.setattr(prices, "fetch_bars", Fetcher(error=ConnectionError("down")))
    res = client.get("/tickers/NVDA/detail")
    assert res.status_code == 200
    assert 'data-state="loading"' in res.text   # T4.11: the page never fetches; the JSON endpoint reports the error
    assert 'id="x-sentiment"' in res.text and 'id="roles"' in res.text    # the other panels survive
    data = client.get("/tickers/NVDA/ohlcv.json")
    assert data.status_code == 200 and data.json()["bars"] == [] and data.json()["error"] == "network"


@pytest.mark.parametrize("category,title", [("no_data", "No price history found"),
                                           ("rate_limited", "Price source is rate limiting")])
def test_error_categories_have_specific_copy(env, monkeypatch, category, title):
    client, _, _, _ = env
    monkeypatch.setattr(prices, "fetch_bars", Fetcher(error=prices.PriceError(category)))
    assert client.get("/tickers/NVDA/ohlcv.json").json()["error"] == category
    assert ticker_detail.ERROR_TEXT[category][0] == title


def test_stale_cache_still_draws_without_fetching(env, monkeypatch):
    client, _, _, home = env
    prices.write_cache(home / "price_cache", "NVDA", weekday_bars(START, NOW.date()), START, NOW.date(),
                       fetched_at=NOW - timedelta(hours=5))
    down = Fetcher(error=ConnectionError("down"))
    monkeypatch.setattr(prices, "fetch_bars", down)
    html = client.get("/tickers/NVDA/detail").text
    assert 'id="td-chart"' in html and 'id="td-fallback"' in html and not down.calls


def test_invalid_symbols_get_the_styled_404(env):
    client, _, _, _ = env
    for path in ("/tickers/bad$sym/detail", "/tickers/" + "A" * 16 + "/detail"):
        res = client.get(path)
        assert res.status_code == 404 and "Ticker not found" in res.text, path
    assert client.get("/tickers/%2e%2e%2fetc/detail").status_code == 404   # decoded slash: no route
    res = client.get("/tickers/bad$sym/ohlcv.json")
    assert res.status_code == 404 and res.json()["bars"] == []


def test_unknown_symbol_renders_empty_states_not_errors(env):
    client, _, _, _ = env
    res = client.get("/tickers/ZZZZ/detail")
    assert res.status_code == 200
    for text in ("No decision for ZZZZ", "No X data yet", "No retail data yet", "No decisions for ZZZZ"):
        assert text in res.text
    assert 'id="forward-chips"' not in res.text


def test_x_panel_gauge_trend_themes_and_posts(env):
    client, _, _, _ = env
    html = client.get("/tickers/NVDA/detail").text
    assert 'class="rn-meter tone-pos"' in html and "+0.62" in html
    assert re.search(r'id="x-trend"[^>]*>.*rising', html, re.S)
    assert "Last 2 scores" in html
    assert re.search(r'<blockquote class="td-quote">&ldquo;Strong quarter', html)
    link = re.search(r'<a href="(https://x\.com/a/status/1)"([^>]*)>', html)
    assert link and 'target="_blank"' in link.group(2) and 'rel="noopener noreferrer' in link.group(2)
    for bad in ("javascript:", "evil.example", "onerror=alert", "x.com/a b"):
        assert f'href="{bad}' not in html and "href=\"//evil" not in html
    x_panel = html.split('id="x-sentiment"')[1].split('id="retail"')[0]
    assert x_panel.count('target="_blank"') == 1    # only the one valid https post link


def test_untrusted_text_is_never_html(env):
    client, ids, _, _ = env
    html = client.get("/tickers/NVDA/detail").text
    assert XSS not in html and "<script>alert" not in html
    assert "&lt;script&gt;alert(&#39;pwn&#39;)&lt;/script&gt;" in html
    assert "<img src=x" not in html
    body = client.get("/tickers/NVDA/ohlcv.json")
    assert body.headers["content-type"].startswith("application/json")
    assert body.headers["cache-control"] == "no-store"
    assert json.loads(body.text)["markers"][-1]["thesis"].endswith(XSS)   # raw in JSON: the JS uses textContent


def test_retail_and_role_panels(env):
    client, ids, _, _ = env
    html = client.get("/tickers/NVDA/detail").text
    assert "30 msgs, 18 up / 6 down, 75.0% bullish" in html
    assert "9" in html and "r/wallstreetbets 9" in html and "r/stocks 4" in html
    assert "rank 3, 220 mentions (+40 in 24h)" in html
    assert 'data-role="trader"' in html and "claude_code/opus" in html and "chatgpt/gpt-5" in html
    assert f'href="/decisions/{ids["d3"]}/report"' in html
    assert f'href="/runs/{ids["run3"]}"' in html


def test_forward_chips_only_when_settlements_exist(env):
    client, ids, _, _ = env
    html = client.get("/tickers/NVDA/detail").text
    assert 'id="forward-chips"' not in html           # the latest decision has none yet
    assert "1d" in html and "+1.2%" in html            # the older decision's chip appears in the history list
    conn = store.connect(client.app.state.db_path)
    try:
        store.add_settlement(conn, decision_id=ids["d3"], horizon_days=5, ret=0.03, excess=0.01, hit=True,
                             bench_ticker="SPY")
    finally:
        conn.close()
    assert 'id="forward-chips"' in client.get("/tickers/NVDA/detail").text


def test_history_list_links_to_runs_and_marks_shadow(env):
    client, ids, _, _ = env
    html = client.get("/tickers/NVDA/detail").text
    assert html.count("data-decision=") == 3   # T5.7: shadow decisions are out of the main history
    assert 'href="/runs/' in html


def test_history_is_capped_with_a_link_to_all(tmp_path, monkeypatch):
    db = tmp_path / "d.db"
    conn = store.connect(db)
    try:
        run = store.start_run(conn, "daily", "timer", started_at="2026-10-01T00:00:00")
        for i in range(30):
            store.add_decision(conn, run_id=run, ticker="NVDA", trade_date=f"2026-09-{i % 28 + 1:02d}", rating="Hold",
                               decided_at=f"2026-09-{i % 28 + 1:02d}T10:{i:02d}:00")
    finally:
        conn.close()
    monkeypatch.setattr(prices, "fetch_bars", Fetcher())
    client = TestClient(create_app(db_path=db, fork_home=tmp_path / "h", results_dir=tmp_path / "r", now=lambda: NOW),
                        base_url="http://127.0.0.1")
    html = client.get("/tickers/NVDA/detail").text
    assert html.count("data-decision=") == 25 and "All 30 decisions" in html


def test_malformed_payloads_do_not_break_the_page(tmp_path, monkeypatch):
    db = tmp_path / "d.db"
    conn = store.connect(db)
    try:
        run = store.start_run(conn, "daily", "timer", started_at="2026-10-01T00:00:00")
        store.add_decision(conn, run_id=run, ticker="NVDA", trade_date="not-a-date", rating="Hold", thesis=None,
                           role_map={"trader": "weird"}, decided_at="2026-10-01T10:00:00")
        store.add_x_payload(conn, run_id=run, ticker="NVDA", status="ok", payload={
            "score": "high", "themes": "oops", "notable_posts": ["str", {"text": None, "url": 5}]})
        store.add_retail_payload(conn, run_id=run, ticker="NVDA", payload={"stocktwits": [], "reddit": {"mentions": "x"}})
    finally:
        conn.close()
    monkeypatch.setattr(prices, "fetch_bars", Fetcher())
    client = TestClient(create_app(db_path=db, fork_home=tmp_path / "h", results_dir=tmp_path / "r", now=lambda: NOW),
                        base_url="http://127.0.0.1")
    assert client.get("/tickers/NVDA/detail").status_code == 200
    assert client.get("/tickers/NVDA/ohlcv.json").status_code == 200


def test_security_headers_and_assets(env):
    client, _, _, _ = env
    res = client.get("/tickers/NVDA/detail")
    assert "script-src 'self'" in res.headers["content-security-policy"]
    for path in ("/static/js/ticker.js", "/static/css/ticker_detail.css",
                 "/static/vendor/lightweight-charts.standalone.production.js"):
        assert client.get(path).status_code == 200, path


def test_vendored_chart_library_is_pinned_and_licensed():
    vendor = Path(STATIC_DIR) / "vendor"
    lib = (vendor / "lightweight-charts.standalone.production.js").read_text(encoding="utf-8")
    assert "Lightweight Charts" in lib[:300] and "v5.2.1" in lib[:300] and "Apache License 2.0" in lib[:300]
    licence = (vendor / "lightweight-charts.LICENSE").read_text(encoding="utf-8")
    assert "Apache License" in licence and "Version 2.0" in licence


def test_ticker_js_never_writes_html():
    src = (Path(STATIC_DIR) / "js" / "ticker.js").read_text(encoding="utf-8")
    assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(|new Function", src)


def test_history_page_links_to_the_detail_page(env):
    client, _, _, _ = env
    assert 'href="/tickers/NVDA/detail"' in client.get("/tickers/NVDA").text


# --- default vendor path (yfinance faked, still offline) -------------------------------------------------

def _frame():
    import pandas as pd

    return pd.DataFrame({"Date": pd.to_datetime(["2026-09-01", "2026-10-22", "2026-10-23"]),
                         "Open": [1.0, 10.0, 11.0], "High": [1.0, 12.0, 12.5], "Low": [1.0, 9.5, 10.5],
                         "Close": [1.0, 11.0, 12.0], "Volume": [5, 1000, 2000]})


def _patch_loader(monkeypatch, behaviour):
    from tradingagents.dataflows.vendors.yahoo import ohlcv as upstream

    seen = {}

    def fake(symbol, as_of, fill_gaps=True):
        seen.update(symbol=symbol, as_of=as_of, fill_gaps=fill_gaps)
        return behaviour()

    monkeypatch.setattr(upstream, "load_ohlcv", fake)
    return seen


def test_default_fetch_uses_upstreams_loader_and_trims_to_the_range(tmp_path, monkeypatch):
    seen = _patch_loader(monkeypatch, _frame)
    result = prices.ohlcv("NVDA", date(2026, 10, 1), date(2026, 10, 23), cache_dir=tmp_path, now=NOW)
    assert seen == {"symbol": "NVDA", "as_of": "2026-10-23", "fill_gaps": False}   # no carried-forward prices
    assert result.ok and result.source == "upstream-yahoo" and result.error is None
    assert [b["time"] for b in result.bars] == ["2026-10-22", "2026-10-23"] and result.bars[1]["volume"] == 2000.0


@pytest.mark.parametrize("raised,category", [
    ("NoMarketDataError", "no_data"),
    ("VendorUnavailableError:Yahoo Finance rate limited after 3 retries", "rate_limited"),
    ("VendorUnavailableError:Yahoo Finance request failed: ConnectionError", "network"),
    ("VendorUnavailableError:Yahoo Finance request failed: ReadTimeout", "network"),
    ("VendorUnavailableError:Yahoo Finance request failed: KeyError", "unavailable"),
])
def test_default_fetch_maps_upstream_vendor_errors(tmp_path, monkeypatch, raised, category):
    from tradingagents.dataflows import errors

    name, _, text = raised.partition(":")
    exc = errors.NoMarketDataError("NVDA") if name == "NoMarketDataError" else errors.VendorUnavailableError(text)

    def boom():
        raise exc

    _patch_loader(monkeypatch, boom)
    result = prices.ohlcv("NVDA", date(2026, 10, 1), date(2026, 10, 23), cache_dir=tmp_path, now=NOW)
    assert (result.bars, result.error) == ((), category)


def test_default_fetch_empty_frame_is_no_data(tmp_path, monkeypatch):
    import pandas as pd

    _patch_loader(monkeypatch, pd.DataFrame)
    assert prices.ohlcv("NVDA", date(2026, 10, 1), date(2026, 10, 23), cache_dir=tmp_path, now=NOW).error == "no_data"
