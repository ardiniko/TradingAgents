"""T4.1: the home page in real (system) Chrome, with zero external requests."""

from urllib.parse import urlparse

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e

LOCAL = {"127.0.0.1", "localhost"}


def test_home_renders_all_panels_and_makes_no_external_requests(page: Page, dash, screenshots):
    requests, console_errors = [], []
    page.on("request", lambda r: requests.append(r.url))
    page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: console_errors.append(str(e)))

    page.goto(dash.url + "/", wait_until="networkidle")

    expect(page).to_have_title("Overview / TradingAgents")
    strip = page.locator("#health-strip")
    for name in ("chatgpt", "claude", "grok"):
        expect(strip.locator(".pill", has_text=name)).to_be_visible()
    expect(strip).to_contain_text("v2.1.310")
    expect(page.locator("#grok-expiry")).to_contain_text("expires in 30h")   # inside the 48h warning
    expect(page.locator("#last-daily")).to_contain_text("6h ago")
    expect(page.locator("#run-lock")).to_contain_text("idle")

    tiles = page.locator("#watchlist .tile")
    expect(tiles).to_have_count(8)
    nvda = page.locator('.tile[data-symbol="NVDA"]')
    expect(nvda).to_contain_text("Buy")
    expect(nvda.locator("a")).to_have_attribute("href", "/tickers/NVDA")
    expect(page.locator('.tile[data-symbol="AAPL"] .badge', has_text="degraded")).to_be_visible()
    expect(page.locator('.tile[data-symbol="ASML"]')).to_contain_text("No decision yet")
    # rating colours carry meaning
    colour = lambda sel: page.locator(sel).evaluate("e => getComputedStyle(e).color")   # noqa: E731
    green, amber, red = (colour(f'.tile[data-symbol="{s}"] .badge-rating') for s in ("NVDA", "AAPL", "TSLA"))
    assert len({green, amber, red}) == 3

    expect(page.locator("#scan tbody tr")).to_have_count(5)
    expect(page.locator("#scan")).to_contain_text("PLTR")
    expect(page.locator("#scan")).to_contain_text("Degraded scan")

    rows = page.locator("#runs tbody tr")
    expect(rows).to_have_count(7)
    expect(page.locator("#runs")).to_contain_text("failed")
    expect(page.locator("#runs")).to_contain_text("running")

    for label in ("Runs", "Scans", "Usage", "Jobs", "Health", "Accuracy"):
        expect(page.locator("nav.nav").get_by_role("link", name=label)).to_be_visible()

    # fonts really loaded from our own static files
    assert page.evaluate("document.fonts.check('14px \"JetBrains Mono\"')")
    # htmx is present and deferred
    assert page.evaluate("typeof window.htmx") == "object"

    # no external traffic: every http(s) request goes to the dashboard origin
    hosts = {urlparse(u).hostname for u in requests if urlparse(u).scheme in ("http", "https")}
    assert hosts == {"127.0.0.1"}, hosts
    assert not [u for u in requests if urlparse(u).scheme not in ("http", "https", "data")]
    assert console_errors == []   # includes CSP violations

    page.screenshot(path=str(screenshots / "home.png"), full_page=True)


@pytest.mark.parametrize("width", [1280, 1920])
def test_home_has_no_horizontal_scroll_at_design_widths(page: Page, dash, width):
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(dash.url + "/")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_unknown_page_shows_styled_404(page: Page, dash):
    response = page.goto(dash.url + "/no-such-page")
    assert response.status == 404
    expect(page.get_by_role("heading", name="Page not found")).to_be_visible()


def test_foreign_host_header_is_refused(page: Page, dash):
    assert page.request.get(dash.url + "/", headers={"Host": "evil.example"}).status == 400
    assert page.request.get(dash.url + "/").status == 200
