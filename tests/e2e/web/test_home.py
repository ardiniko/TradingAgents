"""T4.1: the home page in real (system) Chrome, with zero external requests."""

import os
import re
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
    expect(nvda.locator("a.tile-symbol")).to_have_attribute("href", "/tickers/NVDA")
    expect(nvda.locator("a.tile-chart")).to_have_attribute("href", "/tickers/NVDA/detail")
    expect(nvda.locator("svg polyline")).to_have_count(1)   # real sparkline from the price cache
    expect(nvda.locator(".tile-close")).to_be_visible()
    expect(nvda.locator(".tile-delta")).to_contain_text("%")
    expect(page.locator('.tile[data-symbol="ASML"] svg polyline')).to_have_count(0)
    expect(page.locator("#digest-fact a")).to_have_attribute("href", re.compile(r"^/digests/\d{4}-\d{2}-\d{2}\.html$"))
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


PAGES = ["/", "/runs", "/reports", "/scans", "/usage", "/jobs", "/health", "/tickers/NVDA",
         "/tickers/NVDA/detail", "/accuracy"]


@pytest.mark.parametrize("width", [1280, 1920])
def test_no_page_scrolls_horizontally_at_design_widths(page: Page, dash, width):
    page.set_viewport_size({"width": width, "height": 900})
    for path in PAGES:   # /accuracy is a styled 404 on this branch; it must not overflow either
        page.goto(dash.url + path, wait_until="networkidle")
        overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        assert overflow <= 0, (path, width, overflow)


def test_every_nav_entry_is_reachable_and_marks_the_current_page(page: Page, dash):
    page.goto(dash.url + "/")
    for label, href in [("Overview", "/"), ("Runs", "/runs"), ("Reports", "/reports"), ("Scans", "/scans"),
                        ("Usage", "/usage"), ("Jobs", "/jobs"), ("Health", "/health"), ("Accuracy", "/accuracy")]:
        expect(page.locator("nav.nav").get_by_role("link", name=label, exact=True)).to_have_attribute("href", href)
    for label, href in [("Runs", "/runs"), ("Reports", "/reports"), ("Jobs", "/jobs"), ("Health", "/health")]:
        page.locator("nav.nav").get_by_role("link", name=label, exact=True).click()
        page.wait_for_url(dash.url + href)
        expect(page.locator('nav.nav a[aria-current="page"]')).to_have_text(label)


def test_keyboard_focus_is_visible(page: Page, dash):
    page.goto(dash.url + "/")
    page.keyboard.press("Tab")   # skip link first
    page.keyboard.press("Tab")
    outline = page.evaluate("(() => { const s = getComputedStyle(document.activeElement);"
                            " return [s.outlineStyle, parseFloat(s.outlineWidth)]; })()")
    assert outline[0] != "none" and outline[1] >= 2


def test_screenshots_fixture_stays_out_of_the_repo_unless_opted_in(screenshots):
    in_repo = screenshots.parts[-3:] == ("docs", "screenshots", "phase-4")
    assert in_repo == (os.environ.get("UPDATE_SCREENSHOTS") == "1")


def test_unknown_page_shows_styled_404(page: Page, dash):
    response = page.goto(dash.url + "/no-such-page")
    assert response.status == 404
    expect(page.get_by_role("heading", name="Page not found")).to_be_visible()


def test_foreign_host_header_is_refused(page: Page, dash):
    assert page.request.get(dash.url + "/", headers={"Host": "evil.example"}).status == 400
    assert page.request.get(dash.url + "/").status == 200
