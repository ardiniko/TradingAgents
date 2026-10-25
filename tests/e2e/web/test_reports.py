"""T4.3: the report viewer in real (system) Chrome: list, sections, safe markdown, sandboxed original."""

from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import pytest
from playwright.sync_api import Page, expect

from tests.fork.test_dash_reports import iso, make_report
from tradingagents.fork import store

pytestmark = pytest.mark.e2e

LOCAL = {"127.0.0.1", "localhost"}

NVDA_FILES = {
    "1_analysts/market.md": (
        "## Trend and momentum\n\nNVDA closed above its **50-day** average for the ninth session running; "
        "volume expanded on the breakout and the pullback held the 21-day line.\n\n"
        "| Level | Price | Note |\n|---|---|---|\n| Support | 118.40 | 21-day average |\n"
        "| Resistance | 131.20 | prior high |\n| ATR(14) | 3.62 | normal range |\n\n"
        "- Momentum: RSI 61, not stretched\n- Volatility: contracting into the break\n"),
    "1_analysts/sentiment.md": "Retail mentions are up 40% week on week; the tone is optimistic, not euphoric.",
    "1_analysts/news.md": "- Hyperscaler capex guidance was raised again.\n- Export-licence headline risk is unchanged.",
    "1_analysts/fundamentals.md": ("Data-centre revenue grew **78%** year on year with gross margin near 75%.\n\n"
                                   "> Inventory days are rising, which is the line to watch."),
    "2_research/bull.md": "Bull case: supply stays tight through next year and pricing power holds.",
    "2_research/bear.md": "Bear case: customers are building their own silicon and capex digestion is coming.",
    "2_research/manager.md": "The bull case wins on near-term evidence; size the position for the bear tail.",
    "3_trading/trader.md": "Buy a half position now, add on a retest of 118.40. Stop below 112.",
    "4_risk/aggressive.md": "Take the full position at market; the trend is the edge.",
    "4_risk/conservative.md": "Wait for the earnings print before adding anything.",
    "4_risk/neutral.md": "Half size now, half after the retest.",
    "5_portfolio/decision.md": ("**Rating**: Buy\n\n**Executive Summary**: Accumulate in two tranches; "
                                "the thesis breaks on a close below 112.\n\n"
                                "1. Enter half at market.\n2. Add the rest on a retest of 118.40."),
}
EVIL = ('<script>window.__xss = 1</script>\n\n<img src=x onerror="window.__xss = 2">\n\n'
        '[bad link](javascript:window.__xss=3)\n\n![beacon](http://evil.example/beacon.png)\n\n'
        'Plain text after the attack.')
ORIGINAL = ("<html><body><h1>Original NVDA report</h1><script>window.__ran = 1</script>"
            "<img src='http://evil.example/p.png'></body></html>")


@pytest.fixture(scope="module")
def seeded(dash):
    now = datetime.now(UTC)
    conn = store.connect(dash.db)
    try:
        run = store.start_run(conn, "analysis", "cli", started_at=iso(now - timedelta(hours=4)))
        nvda = store.add_decision(conn, run_id=run, ticker="NVDA", trade_date=now.date().isoformat(),
                                  rating="Buy", thesis="Accumulate in two tranches.",
                                  decided_at=iso(now - timedelta(hours=3)))
        tsla = store.add_decision(conn, run_id=run, ticker="TSLA", trade_date=now.date().isoformat(),
                                  rating="Underweight", thesis="Valuation outruns delivery growth.",
                                  decided_at=iso(now - timedelta(hours=3)))
        bare = store.add_decision(conn, run_id=run, ticker="MSFT", trade_date=now.date().isoformat(),
                                  rating="Hold", thesis="No report saved.", decided_at=iso(now - timedelta(hours=3)))
    finally:
        conn.close()
    make_report(dash.results, "NVDA", now - timedelta(hours=2, minutes=55), files=NVDA_FILES, html=ORIGINAL)
    make_report(dash.results, "TSLA", now - timedelta(hours=2, minutes=50),
                files={"5_portfolio/decision.md": EVIL, "1_analysts/market.md": "Safe text."}, html=ORIGINAL)
    make_report(dash.results, "AAPL", now - timedelta(days=2, hours=1), files={
        "5_portfolio/decision.md": "**Rating**: Hold", "1_analysts/market.md": "Range-bound."})
    return {"nvda": nvda, "tsla": tsla, "msft": bare}


def watch(page: Page):
    seen, problems, dialogs = [], [], []
    page.on("request", lambda r: seen.append(r.url))
    # A fetch the CSP blocks fails before it reaches the network: it is not an external request.
    page.on("requestfailed", lambda r: seen.remove(r.url) if r.url in seen else None)
    page.on("console", lambda m: problems.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: problems.append(str(e)))
    page.on("dialog", lambda d: (dialogs.append(d.message), d.dismiss()))
    return seen, problems, dialogs


def assert_local(seen):
    hosts = {urlparse(u).hostname for u in seen if urlparse(u).scheme in ("http", "https")}
    assert hosts <= LOCAL, f"external requests: {hosts - LOCAL}"


def test_reports_list_and_open(page: Page, dash, seeded, screenshots):
    seen, problems, _ = watch(page)
    page.goto(dash.url + "/reports", wait_until="networkidle")
    rows = page.locator("tr.report-row")
    expect(rows).to_have_count(3)
    expect(rows.nth(0)).to_contain_text("TSLA")                      # newest first
    expect(rows.nth(1)).to_contain_text("NVDA")
    expect(rows.nth(2)).to_contain_text("AAPL")
    expect(rows.nth(2)).to_contain_text("no matching decision")
    expect(rows.nth(1).locator(".row-decision")).to_have_attribute("href", f"/decisions/{seeded['nvda']}/report")
    expect(rows.nth(1)).to_contain_text("KB")
    page.screenshot(path=str(screenshots / "reports.png"), full_page=True)
    rows.nth(1).get_by_role("link", name="Open report").click()
    expect(page.locator("#sec-decision")).to_be_visible()
    assert_local(seen)
    assert not problems, problems


def test_decision_report_sections_toc_and_original(page: Page, dash, seeded, screenshots):
    seen, problems, _ = watch(page)
    page.goto(f"{dash.url}/decisions/{seeded['nvda']}/report", wait_until="networkidle")
    expect(page).to_have_title("NVDA report / TradingAgents")
    head = page.locator("#report-head")
    expect(head).to_contain_text("NVDA")
    expect(head.locator(".badge-rating")).to_have_text("Buy")
    expect(head).to_contain_text("Saved report folder")

    sections = page.locator("section.rsec[data-section]")
    expect(sections).to_have_count(12)
    expect(page.locator("#sec-market table")).to_be_visible()
    expect(page.locator("#sec-decision")).to_contain_text("Accumulate in two tranches")

    # collapsible: the bull case starts closed, opens on click, closes again
    bull = page.locator("#sec-bull details")
    expect(bull).not_to_have_attribute("open", "")
    bull.locator("summary").click()
    expect(page.locator("#sec-bull .md")).to_be_visible()
    bull.locator("summary").click()
    expect(page.locator("#sec-bull .md")).to_be_hidden()

    # sticky table of contents follows the page and jumps to a section
    toc = page.locator("nav.toc")
    expect(toc.get_by_role("link")).to_have_count(13)   # 12 sections + original
    assert page.evaluate("getComputedStyle(document.querySelector('nav.toc')).position") == "sticky"
    toc.get_by_role("link", name="Portfolio manager").click()
    expect(page).to_have_url(f"{dash.url}/decisions/{seeded['nvda']}/report#sec-decision")
    page.mouse.wheel(0, 200)
    expect(toc).to_be_in_viewport()

    # original HTML: lazy sandboxed frame, scripts and remote images blocked
    page.locator("#sec-original summary").click()
    frame = page.frame_locator("iframe.orig-frame")
    expect(frame.locator("h1")).to_have_text("Original NVDA report")
    assert page.evaluate("document.querySelector('iframe.orig-frame').sandbox.value") == ""
    assert not [f for f in page.frames if f.url.endswith(".html") and f.evaluate("window.__ran === 1")]

    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(path=str(screenshots / "report.png"), full_page=False)
    assert_local(seen)
    # the only console noise is the browser refusing the original page's script and remote image
    expected = ("Blocked script execution", "Content Security Policy")
    assert not [p for p in problems if not any(text in p for text in expected)], problems
    assert any("Blocked script execution" in p for p in problems)


def test_untrusted_markdown_never_executes(page: Page, dash, seeded):
    seen, _problems, dialogs = watch(page)
    page.goto(f"{dash.url}/decisions/{seeded['tsla']}/report", wait_until="networkidle")
    body = page.locator("#sec-decision .md")
    expect(body).to_contain_text("<script>window.__xss = 1</script>")   # shown as text
    expect(body).to_contain_text("Plain text after the attack.")
    assert page.evaluate("window.__xss") is None
    assert body.locator("script, img, iframe").count() == 0
    assert body.locator("a[href^='javascript']").count() == 0
    assert not dialogs
    assert not [u for u in seen if "evil.example" in u]
    assert_local(seen)


def test_original_file_route_headers_in_browser(page: Page, dash, seeded):
    page.goto(dash.url + "/reports", wait_until="networkidle")
    href = page.locator("tr.report-row").first.get_by_role("link", name="Open report").get_attribute("href")
    name = href.rsplit("/", 1)[1]
    response = page.goto(f"{dash.url}/reports/file/reports/{name}/complete_report.html")
    assert response.status == 200
    csp = response.headers["content-security-policy"]
    assert "script-src 'none'" in csp and "sandbox" in csp and csp.startswith("default-src 'none'")
    assert page.evaluate("window.__ran") is None
    for bad in ("../../decisions.db", "%2e%2e/decisions.db", "reports/%2e%2e/%2e%2e/home/watchlist.toml"):
        assert page.goto(f"{dash.url}/reports/file/{bad}").status == 404


def test_decision_without_report_shows_empty_state(page: Page, dash, seeded, screenshots):
    response = page.goto(f"{dash.url}/decisions/{seeded['msft']}/report", wait_until="networkidle")
    assert response.status == 200    # T4.9: the decision exists
    expect(page.locator(".empty")).to_contain_text("The report files are not available")
    expect(page.locator("#report-head")).to_contain_text("MSFT")


def test_reports_empty_state_is_reachable_without_reports(page: Page, dash):
    # unknown folder names are a clean 404 page, not a crash
    response = page.goto(dash.url + "/reports/view/NVDA_19990101_000000")
    assert response.status == 404
    expect(page.locator(".error-title")).to_have_text("Page not found")
