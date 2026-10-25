"""T4.12: ticker chart state polish. Template renders with no price summary; the JS carries the messages."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.fork.test_dash_ticker_detail import NOW, Fetcher, seed
from tradingagents.fork.dashboard import prices
from tradingagents.fork.dashboard.app import STATIC_DIR, create_app
from tradingagents.fork.dashboard.prices import PriceError
from tradingagents.fork.dashboard.routes import ticker_detail

JS = Path(STATIC_DIR) / "js" / "ticker.js"


def test_no_price_hack_is_gone_and_summary_is_none():
    assert not hasattr(ticker_detail, "_NoPrice")
    result = prices.PriceResult(symbol="X", error="no_data")
    assert ticker_detail._price_summary(result) is None


@pytest.fixture
def client(tmp_path, monkeypatch):
    db = tmp_path / "decisions.db"
    seed(db)
    monkeypatch.setattr(prices, "fetch_bars", Fetcher(error=PriceError("no_data")))
    app = create_app(db_path=db, fork_home=tmp_path / "home", results_dir=tmp_path / "results", now=lambda: NOW)
    return TestClient(app, base_url="http://127.0.0.1")


def test_detail_page_renders_with_no_price_at_all(client):
    r = client.get("/tickers/NVDA/detail")
    assert r.status_code == 200
    assert "unavailable" in r.text            # last close placeholder
    assert "No daily bars" in r.text


def test_detail_page_for_unknown_symbol_renders(client):
    r = client.get("/tickers/ZZZZ/detail")
    assert r.status_code == 200 and "No daily bars" in r.text


@pytest.mark.parametrize("text", [
    "Price source is rate limiting — try again in a minute",
    "Couldn't reach the price source",
    "No price history for this symbol",
    "Not a valid symbol",
    "Prices unavailable",
    "Showing cached prices (source unavailable)",
])
def test_js_carries_message(text):
    assert text in JS.read_text(encoding="utf-8")


def test_js_never_uses_innerhtml():
    assert "innerHTML" not in JS.read_text(encoding="utf-8")
