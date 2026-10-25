"""T4.2: runs list, run detail and ticker history in real (system) Chrome.

Runs against its own server and DB (seeded through the store APIs by ``seed_runs``) so the shared
``dash`` fixture and the home-page test keep their exact counts.
"""

import socket
import threading
import time
from urllib.parse import urlparse

import pytest
import uvicorn
from playwright.sync_api import Page, expect

from tests.e2e.web.conftest import _Server
from tests.fork.test_dash_runs import NOW, seed_runs
from tradingagents.fork.dashboard.app import create_app

pytestmark = pytest.mark.e2e


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    root = tmp_path_factory.mktemp("runs-dash")
    db = root / "decisions.db"
    ids = seed_runs(db)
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


def watch(page: Page):
    """Collect requests, console errors and any dialog (an executed XSS payload would raise one)."""
    seen = {"requests": [], "errors": [], "dialogs": []}
    page.on("request", lambda r: seen["requests"].append(r.url))
    page.on("console", lambda m: seen["errors"].append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: seen["errors"].append(str(e)))
    page.on("dialog", lambda d: (seen["dialogs"].append(d.message), d.dismiss()))
    return seen


def assert_clean(seen):
    hosts = {urlparse(u).hostname for u in seen["requests"] if urlparse(u).scheme in ("http", "https")}
    assert hosts == {"127.0.0.1"}, hosts
    assert seen["errors"] == [] and seen["dialogs"] == []


def test_runs_list_filters_paging_and_screenshot(page: Page, site, screenshots):
    url, ids = site
    seen = watch(page)
    page.goto(url + "/runs", wait_until="networkidle")
    expect(page).to_have_title("Runs / TradingAgents")
    expect(page.locator("#runs-list tbody tr")).to_have_count(6)
    daily = page.locator(f'tr[data-run="{ids["daily"]}"]')
    expect(daily).to_contain_text("degraded")
    expect(daily).to_contain_text("fallback")
    expect(page.locator(f'tr[data-run="{ids["failed"]}"]')).to_contain_text("timeout")
    expect(page.locator(f'tr[data-run="{ids["running"]}"]')).to_contain_text("running")
    page.screenshot(path=str(screenshots / "runs.png"), full_page=True)

    page.select_option("select[name=kind]", "analysis")
    page.select_option("select[name=status]", "failed")
    page.get_by_role("button", name="Apply").click()
    expect(page).to_have_url(f"{url}/runs?kind=analysis&status=failed&limit=50")
    expect(page.locator("#runs-list tbody tr")).to_have_count(1)
    page.get_by_role("link", name="Clear filters").click()
    expect(page.locator("#runs-list tbody tr")).to_have_count(6)

    page.goto(url + "/runs?limit=4")
    expect(page.locator("#runs-count")).to_have_text("1-4 of 6")
    page.locator("#next-page").click()
    expect(page.locator("#runs-list tbody tr")).to_have_count(2)
    page.locator("#prev-page").click()
    expect(page.locator("#runs-list tbody tr")).to_have_count(4)

    assert page.request.get(url + "/runs?kind=nope").status == 400
    assert_clean(seen)


def test_run_detail_shows_every_section_and_escapes_html(page: Page, site, screenshots):
    url, ids = site
    seen = watch(page)
    page.goto(f"{url}/runs", wait_until="networkidle")
    page.locator(f'tr[data-run="{ids["daily"]}"] a').first.click()
    expect(page).to_have_url(f"{url}/runs/{ids['daily']}")

    head = page.locator("#run-head")
    for text in ("daily", "timer", "0.2.13", "0.7.0", "degraded"):
        expect(head).to_contain_text(text)
    expect(page.locator(".rn-decision")).to_have_count(2)
    nvda = page.locator('.rn-decision[data-ticker="NVDA"]')
    expect(nvda).to_contain_text("Buy")
    expect(nvda).to_contain_text("then chatgpt/gpt-5")
    expect(nvda.locator(".rn-thesis")).to_contain_text("<script>alert('pwn')</script>")   # shown as text
    expect(page.locator("#provider-totals .rn-provider")).to_have_count(2)
    expect(page.locator("#role-calls .rn-row-fb")).to_have_count(1)
    expect(page.locator("#x-payloads .rn-source")).to_have_count(3)
    expect(page.locator("#x-payloads")).to_contain_text("+0.62")
    expect(page.locator("#retail")).to_contain_text("rank 3")
    expect(page.locator("#linked")).to_contain_text("Scan #")
    page.locator("#x-payloads summary").click()
    expect(page.locator("#x-payloads .rn-posts li").first).to_contain_text("Strong quarter")
    # injected markup produced no live element
    assert page.locator("script:not([src])").count() == 0
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.screenshot(path=str(screenshots / "run.png"), full_page=True)

    nvda.get_by_role("link", name="NVDA").click()
    expect(page).to_have_url(f"{url}/tickers/NVDA")
    assert_clean(seen)


def test_unknown_run_is_styled_404(page: Page, site):
    url, _ = site
    response = page.goto(url + "/runs/987654")
    assert response.status == 404
    expect(page.get_by_role("heading", name="Run not found")).to_be_visible()


def test_ticker_page_timeline_history_and_chips(page: Page, site, screenshots):
    url, _ = site
    seen = watch(page)
    page.goto(url + "/tickers/NVDA", wait_until="networkidle")
    expect(page).to_have_title("NVDA / TradingAgents")
    head = page.locator("#ticker-head")
    expect(head).to_contain_text("equity")
    expect(head).to_contain_text("Buy")
    expect(head).to_contain_text("2026-10-26")
    expect(page.locator("#detail-link")).to_have_attribute("href", "/tickers/NVDA/detail")
    expect(page.locator("#timeline circle.rn-marker")).to_have_count(3)   # T5.7: shadow decisions are out of main views
    # marker colours carry the rating: Buy (green) differs from Hold (amber)
    fills = page.locator("#timeline circle.rn-marker").evaluate_all(
        "els => els.map(e => getComputedStyle(e).fill + '|' + getComputedStyle(e).stroke)")
    assert len(set(fills)) >= 2
    expect(page.locator("#history tbody tr")).to_have_count(3)
    expect(page.locator("#history .rn-chip")).to_have_count(2)
    expect(page.locator("#history")).to_contain_text("+1.2%")
    page.locator("#timeline a").last.click()   # the latest marker links to its run
    expect(page).to_have_url(url + "/runs/3")
    page.goto(url + "/tickers/NVDA")
    page.screenshot(path=str(screenshots / "ticker.png"), full_page=True)

    page.goto(url + "/tickers/AAPL")
    expect(page.locator("#history .rn-chip")).to_have_count(0)   # no settlements: chips hidden
    expect(page.locator("#history")).not_to_contain_text("Forward returns")
    assert_clean(seen)


def test_ticker_unknown_symbol_empty_state_and_bad_symbol(page: Page, site):
    url, _ = site
    page.goto(url + "/tickers/ASML")
    expect(page.locator("#history")).to_contain_text("No decisions for ASML")
    expect(page.locator("#timeline")).to_have_count(0)
    assert page.request.get(url + "/tickers/%3Cscript%3E").status == 404
    page.goto(url + "/tickers/BTC-USD")
    expect(page.locator("#ticker-head")).to_contain_text("BTC-USD")


@pytest.mark.parametrize("width", [1280, 1920])
@pytest.mark.parametrize("path", ["/runs", "/runs/3", "/tickers/NVDA"])
def test_pages_have_no_horizontal_scroll(page: Page, site, width, path):
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(site[0] + path)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
