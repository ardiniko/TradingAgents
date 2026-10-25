"""T4.9: report pages with a real-shaped upstream ``complete_report.html`` (inline styles, own meta CSP)
raise zero console CSP violations, and a decision whose report is gone gets a styled page."""

from datetime import UTC, datetime, timedelta

import pytest
from playwright.sync_api import Page, expect

from tests.fork.test_dash_reports import iso, make_report
from tradingagents.fork import store
from tradingagents.reporting import write_report_tree

pytestmark = pytest.mark.e2e

UPSTREAM_LIKE = (
    '<!doctype html><html><head><meta charset="utf-8">'
    "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'\">"
    "<style>body{font:17px serif;color:#222}.masthead{border-bottom:1px solid #ccc}</style></head>"
    '<body><header class="masthead" style="margin:0 0 1rem"><h1 style="color:#123">Original ZZZ report</h1>'
    '</header><svg width="20" height="20" viewBox="0 0 20 20" style="fill:#345"><path d="M0 0h20v20H0z"/></svg>'
    "<main><p style=\"font-weight:600\">Inline styled text.</p></main></body></html>")


def watch(page: Page):
    problems = []
    page.on("console", lambda m: problems.append(m.text) if m.type in ("error", "warning") else None)
    page.on("pageerror", lambda e: problems.append(str(e)))
    return problems


@pytest.fixture(scope="module")
def seeded(dash):
    now = datetime.now(UTC)
    conn = store.connect(dash.db)
    try:
        run = store.start_run(conn, "analysis", "cli", started_at=iso(now - timedelta(hours=4)))
        zzz = store.add_decision(conn, run_id=run, ticker="ZZZ", trade_date=now.date().isoformat(), rating="Buy",
                                 thesis="Inline-style report.", decided_at=iso(now - timedelta(hours=3)))
        gone = store.add_decision(conn, run_id=run, ticker="QQQ", trade_date=now.date().isoformat(),
                                  rating="Sell", thesis="Report files were never kept.",
                                  decided_at=iso(now - timedelta(hours=3)))
    finally:
        conn.close()
    folder = make_report(dash.results, "ZZZ", now - timedelta(hours=2, minutes=55), html=UPSTREAM_LIKE)
    # the real upstream writer too: its page (logo svg, meta CSP, inline CSS) replaces the stand-in
    state = {"trade_date": now.date().isoformat(), "market_report": "Trend is up.",
             "final_trade_decision": "**Rating**: Buy\n\nOriginal ZZZ report body."}
    write_report_tree(state, "ZZZ", folder)
    html = (folder / "complete_report.html").read_text(encoding="utf-8")
    assert "<style>" in html and "Content-Security-Policy" in html
    return {"zzz": zzz, "gone": gone, "folder": folder.name}


def open_original(page: Page):
    page.locator("#sec-original summary").click()
    expect(page.frame_locator("iframe.orig-frame").locator("h1")).to_contain_text("ZZZ")


def test_decision_report_has_no_csp_violation(page: Page, dash, seeded):
    problems = watch(page)
    page.goto(f"{dash.url}/decisions/{seeded['zzz']}/report", wait_until="networkidle")
    open_original(page)
    page.wait_for_timeout(300)
    assert not problems, problems


def test_report_view_has_no_csp_violation(page: Page, dash, seeded):
    problems = watch(page)
    page.goto(f"{dash.url}/reports/view/{seeded['folder']}", wait_until="networkidle")
    open_original(page)
    page.wait_for_timeout(300)
    assert not problems, problems


def test_unresolvable_decision_report_is_a_styled_200(page: Page, dash, seeded):
    response = page.goto(f"{dash.url}/decisions/{seeded['gone']}/report", wait_until="networkidle")
    assert response.status == 200
    expect(page.locator("#report-head")).to_contain_text("QQQ")
    expect(page.locator("#report-head .badge-rating")).to_have_text("Sell")
    expect(page.locator("#report-missing")).to_contain_text("not available")
    expect(page.locator("#report-missing")).to_contain_text("Report files were never kept.")
    assert page.evaluate("getComputedStyle(document.body).backgroundColor") != "rgba(0, 0, 0, 0)"


def test_ticker_detail_hides_dead_report_link(page: Page, dash, seeded):
    page.goto(f"{dash.url}/tickers/QQQ/detail", wait_until="domcontentloaded")
    expect(page.locator("#report-link")).to_have_count(0)
    expect(page.locator("#report-missing")).to_contain_text("report not saved")
    page.goto(f"{dash.url}/tickers/ZZZ/detail", wait_until="domcontentloaded")
    expect(page.locator("#report-link")).to_have_attribute("href", f"/decisions/{seeded['zzz']}/report")
