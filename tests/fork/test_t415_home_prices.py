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


def _seed(home, symbol):
    start = NOW.date() - timedelta(days=60)
    prices.write_cache(prices.default_cache_dir(home), symbol, _bars(), start, NOW.date(), fetched_at=NOW)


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
