"""T4.15: a cold Overview card fills its sparkline and close after load, in real Chrome."""

from datetime import UTC, datetime, timedelta

import pytest
from playwright.sync_api import Page, expect

from tradingagents.fork.dashboard import prices
from tradingagents.fork.dashboard.routes import home_prices

pytestmark = pytest.mark.e2e


def test_cold_card_lazy_loads_prices(page: Page, dash, monkeypatch):
    today = datetime.now(UTC).date()
    bars = [{"time": (today - timedelta(days=45 - i)).isoformat(), "open": 50 + i, "high": 51 + i,
             "low": 49 + i, "close": 50 + i * 0.5, "volume": 1} for i in range(46)]
    monkeypatch.setattr(prices, "fetch_bars", lambda s, a, b: bars)   # offline: the server shares this process
    # earlier offline Overview views in this shared server process may have put ASML in backoff
    monkeypatch.setattr(home_prices, "_backoff", {})
    cache = prices.cache_path(prices.default_cache_dir(dash.home), "ASML")
    cache.unlink(missing_ok=True)
    try:
        page.goto(dash.url + "/", wait_until="networkidle")
        asml = page.locator('.tile[data-symbol="ASML"]')
        expect(asml.locator("svg polyline")).to_have_count(1)
        expect(asml.locator(".tile-close")).to_be_visible()
        expect(asml.locator("[hx-get]")).to_have_count(0)   # swapped out
        expect(page.locator('.tile[data-symbol="NVDA"] svg polyline')).to_have_count(1)
    finally:
        cache.unlink(missing_ok=True)   # keep ASML cold for the other tests sharing this server
