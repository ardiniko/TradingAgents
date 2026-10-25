"""T4.15: Overview cards lazy-load cold prices (page stays cache-only; a fragment fills the card)."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from tradingagents.fork.dashboard import prices
from tradingagents.fork.dashboard.app import create_app

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)


@pytest.fixture
def env(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "watchlist.toml").write_text('symbols = ["NVDA", "AAPL"]\n')
    app = create_app(db_path=tmp_path / "d.db", fork_home=home, results_dir=home / "logs", now=lambda: NOW)
    return TestClient(app, base_url="http://127.0.0.1"), home


def _bars(n=45, base=100.0):
    start = NOW.date() - timedelta(days=n)
    return [{"time": (start + timedelta(days=i)).isoformat(), "open": base + i, "high": base + i,
             "low": base + i, "close": base + i, "volume": 1} for i in range(n)]


def _seed(home, symbol, *, stale=False):
    # covers the sparkline window (today-70d .. today); stale = fetched on an earlier day
    start = NOW.date() - timedelta(days=90)
    fetched = NOW - timedelta(days=2) if stale else NOW
    prices.write_cache(prices.default_cache_dir(home), symbol, _bars(), start, fetched.date(),
                       fetched_at=fetched)


def _tile(body, symbol):
    return body.split(f'data-symbol="{symbol}"')[1].split("</li>")[0]


def test_warm_cache_renders_inline_without_lazy_element(env):
    client, home = env
    _seed(home, "NVDA")
    tile = _tile(client.get("/").text, "NVDA")
    assert "<polyline" in tile and "tile-close" in tile and "hx-get" not in tile


def test_cold_cache_renders_one_lazy_element_per_cold_symbol(env):
    client, home = env
    _seed(home, "NVDA")
    body = client.get("/").text
    assert body.count('hx-get="/fragments/home-price/') == 1
    aapl = _tile(body, "AAPL")
    assert 'hx-get="/fragments/home-price/AAPL"' in aapl
    assert 'hx-trigger="load"' in aapl and 'hx-swap="outerHTML"' in aapl
    assert "style=" not in aapl and "<script" not in aapl


def test_fragment_fills_price_block_matching_inline_markup(env, monkeypatch):
    client, home = env
    monkeypatch.setattr(prices, "fetch_bars", lambda s, a, b: _bars())
    frag = client.get("/fragments/home-price/AAPL")
    assert frag.status_code == 200
    assert "<polyline" in frag.text and "tile-close" in frag.text and "hx-get" not in frag.text
    # the cache is warm now: the page renders the very same block inline
    inline = _tile(client.get("/").text, "AAPL")
    assert frag.text.strip() in inline


def test_fragment_unknown_symbol_is_404_and_never_fetches(env, monkeypatch):
    client, _ = env
    calls = []
    monkeypatch.setattr(prices, "fetch_bars", lambda *a: calls.append(a) or _bars())
    assert client.get("/fragments/home-price/TSLA").status_code == 404
    assert client.get("/fragments/home-price/..%2Fx").status_code == 404
    assert calls == []


def test_fragment_fetch_error_is_no_prices_block_200(env, monkeypatch):
    client, _ = env

    def boom(*a):
        raise ConnectionError("down")

    monkeypatch.setattr(prices, "fetch_bars", boom)
    r = client.get("/fragments/home-price/AAPL")
    assert r.status_code == 200
    assert "no prices" in r.text and 'data-error="network"' in r.text and "hx-get" not in r.text


def test_fragment_unexpected_exception_never_500(env, monkeypatch):
    client, _ = env

    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(prices, "ohlcv", boom)
    r = client.get("/fragments/home-price/AAPL")
    assert r.status_code == 200 and "no prices" in r.text


def test_fragment_inherits_host_and_cross_site_protection(env):
    client, _ = env
    assert client.get("/fragments/home-price/AAPL", headers={"host": "evil.example"}).status_code == 400
    r = client.get("/fragments/home-price/AAPL",
                   headers={"sec-fetch-site": "cross-site", "sec-fetch-mode": "cors"})
    assert r.status_code == 403


def test_fresh_cache_has_no_lazy_element(env):
    client, home = env
    _seed(home, "NVDA")
    assert "hx-get" not in _tile(client.get("/").text, "NVDA")


def test_stale_cache_renders_old_values_plus_lazy_refresh(env):
    client, home = env
    _seed(home, "NVDA", stale=True)
    tile = _tile(client.get("/").text, "NVDA")
    assert "<polyline" in tile and "tile-close" in tile and "no prices" not in tile
    assert 'hx-get="/fragments/home-price/NVDA"' in tile
    assert 'hx-trigger="load"' in tile and 'hx-swap="outerHTML"' in tile


def test_fragment_failed_refetch_keeps_stale_values_with_error(env, monkeypatch):
    client, home = env
    _seed(home, "NVDA", stale=True)

    def boom(*a):
        raise ConnectionError("down")

    monkeypatch.setattr(prices, "fetch_bars", boom)
    r = client.get("/fragments/home-price/NVDA")
    assert r.status_code == 200
    assert "tile-close" in r.text and "no prices" not in r.text and 'data-error="network"' in r.text


def test_fragment_response_never_retriggers(env, monkeypatch):
    client, home = env
    _seed(home, "NVDA", stale=True)
    monkeypatch.setattr(prices, "fetch_bars", lambda s, a, b: _bars())
    ok = client.get("/fragments/home-price/NVDA").text
    monkeypatch.setattr(prices, "fetch_bars", lambda *a: (_ for _ in ()).throw(ConnectionError()))
    _seed(home, "NVDA", stale=True)
    failed = client.get("/fragments/home-price/NVDA").text
    cold = client.get("/fragments/home-price/AAPL").text
    for text in (ok, failed, cold):
        assert "hx-trigger" not in text and "hx-get" not in text


# --- T4.17: per-symbol backoff after a failed fetch ---------------------------------------------


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    from tradingagents.fork.dashboard.routes import home_prices
    state = {"t": 1000.0}
    monkeypatch.setattr(home_prices, "_backoff", {})
    monkeypatch.setattr(home_prices, "_monotonic", lambda: state["t"])
    return state


def _failing(calls):
    def boom(symbol, *a):
        calls.append(symbol)
        raise ConnectionError("down")
    return boom


def test_backoff_second_get_does_not_fetch(env, monkeypatch):
    client, _ = env
    calls = []
    monkeypatch.setattr(prices, "fetch_bars", _failing(calls))
    assert client.get("/fragments/home-price/AAPL").status_code == 200
    r = client.get("/fragments/home-price/AAPL")
    assert calls == ["AAPL"]
    assert r.status_code == 200 and "no prices" in r.text and "hx-get" not in r.text


def test_backoff_serves_stale_values_without_fetch(env, monkeypatch):
    client, home = env
    _seed(home, "NVDA", stale=True)
    calls = []
    monkeypatch.setattr(prices, "fetch_bars", _failing(calls))
    client.get("/fragments/home-price/NVDA")
    r = client.get("/fragments/home-price/NVDA")
    assert calls == ["NVDA"]
    assert r.status_code == 200 and "tile-close" in r.text and "no prices" not in r.text


def test_backoff_expires_then_fetches_again(env, monkeypatch, clock):
    from tradingagents.fork.dashboard.routes import home_prices
    client, _ = env
    calls = []
    monkeypatch.setattr(prices, "fetch_bars", _failing(calls))
    client.get("/fragments/home-price/AAPL")
    clock["t"] += home_prices.BACKOFF_SECONDS - 1
    client.get("/fragments/home-price/AAPL")
    assert len(calls) == 1
    clock["t"] += 2
    client.get("/fragments/home-price/AAPL")
    assert len(calls) == 2


def test_success_clears_backoff(env, monkeypatch, clock):
    from tradingagents.fork.dashboard.routes import home_prices
    client, _ = env
    monkeypatch.setattr(prices, "fetch_bars", _failing([]))
    client.get("/fragments/home-price/AAPL")
    assert "AAPL" in home_prices._backoff
    clock["t"] += home_prices.BACKOFF_SECONDS + 1
    monkeypatch.setattr(prices, "fetch_bars", lambda s, a, b: _bars())
    assert "<polyline" in client.get("/fragments/home-price/AAPL").text
    assert "AAPL" not in home_prices._backoff


def test_backoff_is_per_symbol(env, monkeypatch):
    client, _ = env
    calls = []

    def selective(symbol, a, b):
        calls.append(symbol)
        if symbol == "AAPL":
            raise ConnectionError("down")
        return _bars()

    monkeypatch.setattr(prices, "fetch_bars", selective)
    client.get("/fragments/home-price/AAPL")
    ok = client.get("/fragments/home-price/NVDA")
    assert "<polyline" in ok.text
    assert calls == ["AAPL", "NVDA"]


def test_unexpected_exception_sets_backoff(env, monkeypatch):
    from tradingagents.fork.dashboard.routes import home_prices
    client, _ = env
    flags = []

    def boom(*a, **k):
        flags.append(k.get("allow_fetch"))
        raise RuntimeError("boom")

    monkeypatch.setattr(prices, "ohlcv", boom)
    client.get("/fragments/home-price/AAPL")
    assert "AAPL" in home_prices._backoff
    assert client.get("/fragments/home-price/AAPL").status_code == 200
    assert flags == [True, False]


def test_home_note_no_longer_promises_first_chart_view(env):
    client, _ = env
    body = client.get("/").text
    assert 'id="no-price-cache"' in body and "first chart view" not in body
