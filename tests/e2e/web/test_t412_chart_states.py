"""T4.12: ticker chart error and stale states in real Chrome. The price fetch is stubbed per symbol."""

import json
import socket
import threading
import time

import pytest
import uvicorn
from playwright.sync_api import Page, Route, expect

from tests.e2e.web.conftest import _Server
from tests.e2e.web.test_ticker_detail import assert_clean, watch
from tests.fork.test_dash_ticker_detail import NOW, seed, weekday_bars
from tradingagents.fork.dashboard import prices
from tradingagents.fork.dashboard.app import create_app
from tradingagents.fork.dashboard.prices import PriceError

pytestmark = pytest.mark.e2e

BY_SYMBOL = {"RLIM": "rate_limited", "NETW": "network", "NODA": "no_data", "UNAV": "unavailable"}


def stub_fetch(symbol, start, end):
    if symbol in BY_SYMBOL:
        raise PriceError(BY_SYMBOL[symbol])
    return weekday_bars(start, end)


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    root = tmp_path_factory.mktemp("t412-dash")
    db = root / "decisions.db"
    seed(db)
    patch = pytest.MonkeyPatch()
    patch.setattr(prices, "fetch_bars", stub_fetch)
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    app = create_app(db_path=db, fork_home=root / "home", results_dir=root / "results", now=lambda: NOW)
    server = _Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("dashboard server did not start")
        time.sleep(0.05)
    yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    server.should_exit = True
    thread.join(timeout=10)
    sock.close()
    patch.undo()


def _expect_error(page: Page, text: str):
    expect(page.locator("#td-chart")).to_have_attribute("data-state", "error")
    expect(page.locator("#td-chart-state")).to_have_text(text)
    expect(page.locator("#td-chart-state")).to_be_visible()


@pytest.mark.parametrize("symbol,text", [
    ("RLIM", "Price source is rate limiting — try again in a minute"),
    ("NETW", "Couldn't reach the price source"),
    ("NODA", "No price history for this symbol"),
    ("UNAV", "Prices unavailable"),
])
def test_error_category_message(page: Page, site, symbol, text):
    seen = watch(page)
    resp = page.goto(f"{site}/tickers/{symbol}/detail", wait_until="networkidle")
    assert resp.status == 200
    _expect_error(page, text)
    assert_clean(seen)


def test_invalid_symbol_message(page: Page, site):
    """The page 404s a bad symbol, so stub the JSON endpoint of a valid page with the 404 body."""
    def fulfil(route: Route):
        route.fulfill(status=404, content_type="application/json",
                      body=json.dumps({"error": "invalid_symbol", "bars": [], "markers": []}))

    page.route("**/tickers/NVDA/ohlcv.json", fulfil)
    seen = watch(page)
    page.goto(f"{site}/tickers/NVDA/detail", wait_until="networkidle")
    _expect_error(page, "Not a valid symbol")
    # the stubbed 404 is deliberate: drop its response line and Chrome's matching console message, nothing else
    seen["errors"] = [e for e in seen["errors"]
                      if not e.startswith("404 ") and e != "Failed to load resource: the server responded with a status of 404 (Not Found)"]
    assert_clean(seen)


def test_unknown_error_category_falls_back(page: Page, site):
    page.route("**/tickers/NVDA/ohlcv.json", lambda route: route.fulfill(
        content_type="application/json", body=json.dumps({"error": "weird_new_thing", "bars": [], "markers": []})))
    seen = watch(page)
    page.goto(f"{site}/tickers/NVDA/detail", wait_until="networkidle")
    _expect_error(page, "Prices unavailable")
    assert_clean(seen)


def test_stale_notice_shows_and_chart_still_draws(page: Page, site):
    def stale(route: Route):
        body = route.fetch().json()
        body["stale"] = True
        route.fulfill(content_type="application/json", body=json.dumps(body))

    page.route("**/tickers/NVDA/ohlcv.json", stale)
    seen = watch(page)
    page.goto(f"{site}/tickers/NVDA/detail", wait_until="networkidle")
    expect(page.locator("#td-chart")).to_have_attribute("data-state", "ready")
    expect(page.locator("#td-stale")).to_have_text("Showing cached prices (source unavailable)")
    expect(page.locator("#td-stale")).to_be_visible()
    assert_clean(seen)


def test_fresh_data_has_no_stale_notice(page: Page, site):
    seen = watch(page)
    page.goto(f"{site}/tickers/NVDA/detail", wait_until="networkidle")
    expect(page.locator("#td-chart")).to_have_attribute("data-state", "ready")
    expect(page.locator("#td-stale")).to_be_hidden()
    assert_clean(seen)
