"""T4.6: ticker deep-dive in real (system) Chrome: canvas chart, decision markers, tooltip, JS-off fallback.

Own server + seeded DB. The price fetch is stubbed in the server process (it runs in a thread of this
test process), so nothing leaves the machine and the chart library is served from /static.
"""

import socket
import threading
import time
from urllib.parse import urlparse

import pytest
import uvicorn
from playwright.sync_api import Browser, Page, expect

from tests.e2e.web.conftest import _Server
from tests.fork.test_dash_ticker_detail import NOW, XSS, seed, weekday_bars
from tradingagents.fork import store
from tradingagents.fork.dashboard import prices
from tradingagents.fork.dashboard.app import create_app
from tradingagents.fork.dashboard.prices import PriceError

pytestmark = pytest.mark.e2e


def stub_fetch(symbol, start, end):
    if symbol == "FAIL":
        raise PriceError("rate_limited")
    return weekday_bars(start, end)


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    root = tmp_path_factory.mktemp("td-dash")
    db = root / "decisions.db"
    ids = seed(db)
    conn = store.connect(db)
    try:
        run = store.start_run(conn, "analysis", "cli", started_at="2026-10-20T09:00:00")
        store.add_decision(conn, run_id=run, ticker="FAIL", trade_date="2026-10-20", rating="Sell",
                           thesis="Throttled symbol.", decided_at="2026-10-20T09:30:00")
    finally:
        conn.close()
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
    yield f"http://127.0.0.1:{sock.getsockname()[1]}", ids
    server.should_exit = True
    thread.join(timeout=10)
    sock.close()
    patch.undo()


def watch(page: Page):
    seen = {"requests": [], "errors": [], "dialogs": []}
    page.on("request", lambda r: seen["requests"].append(r.url))
    page.on("console", lambda m: seen["errors"].append(m.text) if m.type in ("error", "warning") else None)
    page.on("pageerror", lambda e: seen["errors"].append(str(e)))
    page.on("response", lambda r: seen["errors"].append(f"{r.status} {r.url}") if r.status >= 400 else None)
    page.on("dialog", lambda d: (seen["dialogs"].append(d.message), d.dismiss()))
    return seen


def assert_clean(seen):
    hosts = {urlparse(u).hostname for u in seen["requests"] if urlparse(u).scheme in ("http", "https")}
    assert hosts == {"127.0.0.1"}, hosts
    assert seen["errors"] == [], seen["errors"]     # includes CSP violations
    assert seen["dialogs"] == []


def sweep_for(page: Page, text: str, step: int = 4) -> str | None:
    """Move the pointer right to left across the chart until the tooltip contains ``text``."""
    box = page.locator("#td-chart").bounding_box()
    y = box["y"] + box["height"] * 0.4
    tip = page.locator(".td-tip")
    x = box["x"] + box["width"] - 30
    while x > box["x"] + 40:
        page.mouse.move(x, y)
        if tip.is_visible() and text in tip.inner_text():
            return tip.inner_text()
        x -= step
    return None


def test_chart_renders_with_markers_and_screenshot(page: Page, site, screenshots):
    url, ids = site
    seen = watch(page)
    page.goto(url + "/tickers/NVDA/detail", wait_until="networkidle")
    chart = page.locator("#td-chart")
    expect(chart).to_have_attribute("data-state", "ready")
    expect(chart).to_have_attribute("data-markers", "3")          # Hold, Overweight, Buy; the shadow call is skipped
    assert int(chart.get_attribute("data-bars")) > 100
    assert page.locator("#td-chart canvas").count() >= 2
    box = page.locator("#td-chart canvas").first.bounding_box()
    assert box and box["width"] > 600 and box["height"] > 300
    expect(page.locator("#td-fallback")).to_be_hidden()          # the table steps aside once the chart is up
    expect(page.locator("#td-ranges")).to_be_visible()
    expect(page.locator("#x-sentiment")).to_contain_text("+0.62")
    expect(page.locator("#x-trend")).to_contain_text("rising")
    expect(page.locator("#retail")).to_contain_text("rank 3")
    expect(page.locator('#roles [data-role="trader"]')).to_contain_text("claude_code/opus")
    expect(page.locator("#report-link")).to_have_attribute("href", f"/decisions/{ids['d3']}/report")
    expect(page.locator("#history li[data-decision]")).to_have_count(3)   # T5.7: shadow decisions are out of main views
    page.screenshot(path=str(screenshots / "ticker_detail.png"), full_page=True)
    assert_clean(seen)


def test_tooltip_shows_rating_and_thesis_as_text(page: Page, site):
    url, _ = site
    seen = watch(page)
    page.goto(url + "/tickers/NVDA/detail", wait_until="networkidle")
    expect(page.locator("#td-chart")).to_have_attribute("data-state", "ready")
    overweight = sweep_for(page, "Supply improves.")
    assert overweight and "Overweight" in overweight and "2026-10-21" in overweight
    # the latest call carries the hostile thesis: it must appear literally, never as markup
    latest = sweep_for(page, "Demand outruns supply.", step=3)
    assert latest and "<script>alert('pwn')</script>" in latest
    assert page.locator(".td-tip script").count() == 0
    assert_clean(seen)


def test_range_buttons_change_the_visible_window(page: Page, site):
    url, _ = site
    page.goto(url + "/tickers/NVDA/detail", wait_until="networkidle")
    one_month, everything = page.get_by_role("button", name="1M"), page.get_by_role("button", name="All")
    one_month.click()
    expect(one_month).to_have_attribute("aria-pressed", "true")
    expect(everything).to_have_attribute("aria-pressed", "false")
    everything.click()
    expect(everything).to_have_attribute("aria-pressed", "true")


def test_without_javascript_the_table_is_the_chart(browser: Browser, site):
    url, _ = site
    context = browser.new_context(java_script_enabled=False, viewport={"width": 1400, "height": 900})
    try:
        page = context.new_page()
        page.goto(url + "/tickers/NVDA/detail")
        expect(page.locator("#td-fallback")).to_be_visible()
        expect(page.locator("#td-fallback tbody tr")).to_have_count(30)
        expect(page.locator("#td-chart canvas")).to_have_count(0)
        expect(page.locator("#x-sentiment")).to_contain_text("+0.62")      # everything else is server-rendered
        expect(page.locator("#roles")).to_contain_text("research manager")
        expect(page.locator("#td-ranges")).to_be_hidden()
    finally:
        context.close()


def test_hostile_text_never_executes(page: Page, site):
    url, _ = site
    seen = watch(page)
    page.goto(url + "/tickers/NVDA/detail", wait_until="networkidle")
    expect(page.locator("#roles .td-thesis")).to_contain_text(XSS)       # visible as literal text
    expect(page.locator("#x-posts")).to_contain_text("Strong quarter " + XSS)
    expect(page.locator("#x-themes")).to_contain_text(XSS)
    assert page.locator("#x-posts script, #x-themes script, #roles script, #retail script").count() == 0
    links = page.locator("#x-posts a")
    expect(links).to_have_count(1)
    expect(links.first).to_have_attribute("target", "_blank")
    rel = links.first.get_attribute("rel")
    assert "noopener" in rel and "noreferrer" in rel
    assert_clean(seen)


def test_price_failure_is_an_error_state_in_the_browser(page: Page, site):
    url, _ = site
    seen = watch(page)
    resp = page.goto(url + "/tickers/FAIL/detail", wait_until="networkidle")
    assert resp.status == 200
    # T4.11: the page renders from cache only, so the failure surfaces when the chart JS asks the JSON endpoint
    expect(page.locator("#td-chart")).to_have_attribute("data-state", "error")
    expect(page.locator("#td-chart-state")).to_have_text("Price source is rate limiting — try again in a minute")
    expect(page.locator("#td-head")).to_contain_text("Sell")              # decision panels still render
    expect(page.locator("#roles")).to_contain_text("Throttled symbol.")
    assert_clean(seen)


def test_history_page_links_into_the_deep_dive(page: Page, site):
    url, _ = site
    page.goto(url + "/tickers/NVDA", wait_until="networkidle")
    page.get_by_role("link", name="Price chart and sentiment").click()
    expect(page).to_have_url(url + "/tickers/NVDA/detail")
    expect(page.locator("#td-chart")).to_have_attribute("data-state", "ready")


def test_invalid_symbol_is_a_styled_404(page: Page, site):
    url, _ = site
    resp = page.goto(url + "/tickers/bad$sym/detail")
    assert resp.status == 404
    expect(page.locator("body")).to_contain_text("Ticker not found")
