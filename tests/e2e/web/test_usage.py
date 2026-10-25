"""T4.7: the usage page in real (system) Chrome: cards, gauge, role map, zero external requests."""

from urllib.parse import urlparse

import pytest
from playwright.sync_api import Page, expect

from tradingagents.fork import store

pytestmark = pytest.mark.e2e


def _role(provider, model, calls=1, failures=0, tin=0, tout=0, wall_ms=0, fallback_from=None, by=None):
    entry = {"provider": provider, "model": model, "calls": calls, "failures": failures,
             "input_tokens": tin, "output_tokens": tout, "wall_ms": wall_ms}
    if fallback_from:
        entry["fallback_from"] = fallback_from
    if by:
        entry["by_provider"] = by
    return entry


@pytest.fixture(scope="module")
def usage_seed(dash):
    """Usage rows hung on the runs the shared seed already made, so other pages' counts stay put."""
    conn = store.connect(dash.db)
    try:
        runs = {r.status: r for r in store.recent_runs(conn, 20)}   # latest run per status
        running, daily = runs["running"], runs["degraded"]
        older = [r for r in store.recent_runs(conn, 20) if r.status == "ok"]
        store.add_role_calls(conn, running.id, {"roles": {
            "market_analyst": _role("chatgpt", "gpt-6-luna", calls=12, tin=48_000, tout=9_000, wall_ms=95_000),
            "trader": _role("chatgpt", "gpt-6.1-sol", calls=3, failures=1, tin=9_000, tout=2_000, wall_ms=40_000),
            "portfolio_manager": _role("chatgpt", "gpt-6.1-sol", calls=1, tin=4_000, tout=700, wall_ms=22_000,
                                       fallback_from="claude_code", by={
                                           "claude_code": {"model": "opus", "calls": 1, "failures": 1,
                                                           "input_tokens": 0, "output_tokens": 0, "wall_ms": 2_000},
                                           "chatgpt": {"model": "gpt-6.1-sol", "calls": 1, "failures": 0,
                                                       "input_tokens": 4_000, "output_tokens": 700, "wall_ms": 22_000}}),
            "bull_researcher": _role("claude_code", "opus", calls=2, tin=6_000, tout=1_500, wall_ms=31_000),
            "sentiment_analyst": _role("grok_build", "grok-4.7", calls=1, tin=20_000, tout=7_800, wall_ms=61_000),
            "x_fetch": _role("grok_build", "grok-4.7", calls=2, tin=88_000, tout=9_000, wall_ms=170_000),
        }}, ticker="NVDA")
        for index, run in enumerate(older[:3]):
            store.add_role_calls(conn, run.id, {"roles": {
                "market_analyst": _role("chatgpt", "gpt-6-luna", calls=10 + index * 3, tin=40_000, tout=8_000,
                                        wall_ms=80_000),
                "bear_researcher": _role("claude_code", "sonnet", calls=1, tin=1_200, tout=400, wall_ms=9_000,
                                         fallback_from="chatgpt", by={
                                             "chatgpt": {"model": "gpt-6-luna", "calls": 1, "failures": 1,
                                                         "input_tokens": 0, "output_tokens": 0, "wall_ms": 300},
                                             "claude_code": {"model": "sonnet", "calls": 1, "failures": 0,
                                                             "input_tokens": 1_200, "output_tokens": 400,
                                                             "wall_ms": 9_000}}),
            }}, ticker="AAPL")
        store.add_x_payload(conn, ticker="AAPL", status="unavailable", reason="rate_limited", run_id=daily.id,
                            usage={"input_tokens": 3_000, "output_tokens": 0, "wall_ms": 12_000})
        store.add_x_payload(conn, ticker="TSLA", status="ok", run_id=older[0].id,
                            usage={"input_tokens": 41_000, "output_tokens": 5_000, "wall_ms": 98_000})
    finally:
        conn.close()


def test_usage_page_shows_cards_gauge_role_map_and_makes_no_external_requests(page: Page, dash, usage_seed, screenshots):
    requests, console_errors = [], []
    page.on("request", lambda r: requests.append(r.url))
    page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: console_errors.append(str(e)))

    page.goto(dash.url + "/usage?days=14", wait_until="networkidle")

    expect(page).to_have_title("Usage / TradingAgents")
    expect(page.locator("nav.nav a[aria-current=page]")).to_have_text("Usage")
    for provider in ("chatgpt", "claude_code", "grok_build", "grok_x"):
        expect(page.locator(f'.pcard[data-provider="{provider}"]')).to_be_visible()

    chatgpt = page.locator('.pcard[data-provider="chatgpt"]')
    expect(chatgpt.locator('[data-metric="calls"]')).not_to_have_text("0")
    expect(chatgpt.locator('[data-metric="fb-in"]')).to_have_text("1")        # PM fell back to chatgpt
    expect(chatgpt.locator('[data-metric="fb-out"]')).to_have_text("3")       # three bear-researcher fallbacks
    expect(chatgpt.locator(".spark polyline")).to_have_count(1)               # server-side inline SVG
    expect(page.locator('.pcard[data-provider="claude_code"] [data-metric="failures"]')).to_have_text("1")
    expect(page.locator('.pcard[data-provider="grok_x"] [data-metric="calls"]')).not_to_have_text("0")

    expect(page.locator("#x-days tbody tr")).not_to_have_count(0)
    expect(page.locator("#failures")).to_contain_text("rate limited")
    expect(page.locator("#failures")).to_contain_text("timeout")

    expect(page.locator('[data-metric="opus-today"]')).to_have_text("3")      # 1 failed PM attempt + 2 bull calls
    expect(page.locator("#grok-gauge .gauge-fill")).to_be_visible()
    width = page.locator("#grok-gauge .gauge-fill").evaluate("e => e.getBoundingClientRect().width")
    assert width > 0

    rows = page.locator("#role-map tbody tr")
    expect(rows).to_have_count(13)
    pm = page.locator('#role-map tr[data-role="portfolio_manager"]')
    expect(pm).to_contain_text("claude_code")
    expect(pm).to_contain_text("opus")
    expect(pm).to_contain_text("chatgpt:gpt-6.1-sol")
    expect(page.locator('#role-map tr[data-role="market_analyst"] .badge', has_text="tools")).to_be_visible()
    expect(page.locator('#role-map tr[data-role="trader"] .badge', has_text="tools")).to_have_count(0)

    hosts = {urlparse(u).hostname for u in requests if urlparse(u).scheme in ("http", "https")}
    assert hosts == {"127.0.0.1"}, hosts
    assert not [u for u in requests if urlparse(u).scheme not in ("http", "https", "data")]
    assert console_errors == []   # includes CSP violations

    page.screenshot(path=str(screenshots / "usage.png"), full_page=True)


def test_window_switcher_changes_the_window(page: Page, dash, usage_seed):
    page.goto(dash.url + "/usage")
    expect(page.locator(".window[aria-current=true]")).to_have_text("14d")
    page.get_by_role("link", name="7d").click()
    expect(page).to_have_url(dash.url + "/usage?days=7")
    expect(page.locator(".usage-sub")).to_contain_text("last 7 days")


def test_invalid_window_shows_a_styled_422(page: Page, dash):
    response = page.goto(dash.url + "/usage?days=500")
    assert response.status == 422
    expect(page.get_by_role("heading", name="Invalid window")).to_be_visible()


@pytest.mark.parametrize("width", [1280, 1920])
def test_usage_has_no_horizontal_scroll_at_design_widths(page: Page, dash, usage_seed, width):
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(dash.url + "/usage", wait_until="networkidle")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
