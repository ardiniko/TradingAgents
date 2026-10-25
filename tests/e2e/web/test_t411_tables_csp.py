"""T4.11: a report whose markdown has aligned tables raises zero console CSP violations and keeps alignment."""

from datetime import UTC, datetime, timedelta

import pytest
from playwright.sync_api import Page, expect

from tests.fork.test_dash_reports import make_report
from tradingagents.reporting import write_report_tree

pytestmark = pytest.mark.e2e

TABLE = "| Metric | Note | Value |\n|:--|:-:|--:|\n| P/E | rich | 31.0 |\n| Margin | steady | 24.5 |\n"


@pytest.fixture(scope="module")
def folder(dash):
    root = make_report(dash.results, "TBL", datetime.now(UTC) - timedelta(hours=1), files={}, html=None)
    state = {"trade_date": "2026-10-26", "market_report": "Trend is up.\n\n" + TABLE,
             "final_trade_decision": "**Rating**: Buy\n\n" + TABLE}
    write_report_tree(state, "TBL", root)
    return root.name


def test_aligned_tables_raise_no_csp_errors_and_stay_aligned(page: Page, dash, folder):
    problems = []
    page.on("console", lambda m: problems.append(m.text) if m.type in ("error", "warning") else None)
    page.on("pageerror", lambda e: problems.append(str(e)))
    page.goto(f"{dash.url}/reports/view/{folder}", wait_until="networkidle")
    cell = page.locator(".md td.ta-right").first
    expect(cell).to_be_visible()
    assert cell.evaluate("el => getComputedStyle(el).textAlign") == "right"
    assert page.locator(".md th.ta-center").first.evaluate("el => getComputedStyle(el).textAlign") == "center"
    assert page.locator(".md [style]").count() == 0
    page.wait_for_timeout(300)
    assert not problems, problems
