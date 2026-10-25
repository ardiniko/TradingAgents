"""T5.2: the accuracy page in real (system) Chrome, on its own server and DB (seeded through the store)."""

import socket
import threading
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import pytest
import uvicorn
from playwright.sync_api import Page, expect

from tests.e2e.web.conftest import _Server
from tradingagents.fork import store
from tradingagents.fork.dashboard.app import create_app
from tradingagents.fork.scoring import is_hit

pytestmark = pytest.mark.e2e

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)
PROVIDERS = [("chatgpt", "gpt-6.1-sol"), ("claude_code", "opus")]
RATINGS = ["Buy", "Overweight", "Hold", "Sell", "Underweight"]
TICKERS = [("NVDA", "us_equity"), ("MSFT", "us_equity"), ("BTC-USD", "crypto"), ("SPY", "us_etf")]


def answered(conn, run, did, ticker, provider, model, *, shadow=False):
    """T5.7: the accuracy page attributes the PM provider from role_calls (who answered), not role_map."""
    role = "portfolio_manager_shadow" if shadow else "portfolio_manager"
    store.add_role_calls(conn, run, {"roles": {role: {"provider": provider, "model": model, "calls": 1}}},
                         decision_id=did, ticker=ticker)


def seed_accuracy(db):
    conn = store.connect(db)
    try:
        run = store.start_run(conn, "daily", "timer", started_at="2026-08-01T00:00:00")
        for i in range(36):
            provider, model = PROVIDERS[0 if i < 24 else 1]
            ticker, klass = TICKERS[i % len(TICKERS)]
            rating = RATINGS[i % len(RATINGS)]
            excess = (0.012 if i % 3 else -0.02) * (1 if i % 2 else 0.6)
            did = store.add_decision(
                conn, run_id=run, ticker=ticker, asset_class=klass, rating=rating,
                trade_date=(datetime(2026, 8, 3).date() + timedelta(days=i)).isoformat(),
                role_map={"portfolio_manager": {"provider": provider, "model": model}})
            answered(conn, run, did, ticker, provider, model)
            for horizon in (5, 20) if i < 12 else (5,):
                store.add_settlement(conn, decision_id=did, horizon_days=horizon, close_at_decision=100.0,
                                     close_at_horizon=102.0, ret=excess + 0.004, bench_ticker="SPY",
                                     bench_ret=0.004, excess=excess, hit=is_hit(rating, excess),
                                     settled_at=f"2026-10-{1 + i % 25:02d}T00:00:00")
        for i in range(4):   # shadow A/B on another provider, same horizon
            did = store.add_decision(conn, run_id=run, ticker="NVDA", asset_class="us_equity", rating="Hold",
                                     trade_date=(datetime(2026, 8, 3).date() + timedelta(days=i)).isoformat(),
                                     shadow=True, role_map={"portfolio_manager": {"provider": "grok_build",
                                                                                  "model": "grok-4.7"}})
            answered(conn, run, did, "NVDA", "grok_build", "grok-4.7", shadow=True)
            store.add_settlement(conn, decision_id=did, horizon_days=5, close_at_decision=100.0,
                                 close_at_horizon=99.0, ret=-0.01, bench_ticker="SPY", bench_ret=0.0,
                                 excess=-0.05, hit=False, settled_at="2026-10-20T00:00:00")
        evil = store.add_decision(conn, run_id=run, ticker="XSS", asset_class="us_equity", rating="Buy",
                                  trade_date="2026-09-30",
                                  role_map={"portfolio_manager": {"provider": "<img src=x onerror=alert(1)>",
                                                                  "model": "m"}})
        answered(conn, run, evil, "XSS", "<img src=x onerror=alert(1)>", "m")
        store.add_settlement(conn, decision_id=evil, horizon_days=5, close_at_decision=1.0, close_at_horizon=1.1,
                             ret=0.1, bench_ticker="SPY", bench_ret=0.0, excess=0.1, hit=True,
                             settled_at="2026-10-26T00:00:00")
    finally:
        conn.close()


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    root = tmp_path_factory.mktemp("accuracy-dash")
    db = root / "decisions.db"
    seed_accuracy(db)
    empty_db = root / "empty.db"
    store.connect(empty_db).close()
    servers = []
    urls = []
    for path in (db, empty_db):
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        app = create_app(db_path=path, fork_home=root / "home", results_dir=root / "results", now=lambda: NOW)
        server = _Server(uvicorn.Config(app, log_level="warning"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 15
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("dashboard server did not start")
            time.sleep(0.05)
        servers.append((server, thread, sock))
        urls.append(f"http://127.0.0.1:{sock.getsockname()[1]}")
    yield urls
    for server, thread, sock in servers:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()


def watch(page: Page):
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


def test_accuracy_page_renders_stats_groups_curve_and_ab(page: Page, site, screenshots):
    seen = watch(page)
    page.goto(site[0] + "/accuracy?horizon=5", wait_until="networkidle")

    expect(page).to_have_title("Accuracy / TradingAgents")
    expect(page.locator("nav.nav a[aria-current=page]")).to_have_text("Accuracy")
    expect(page.locator("#forward-note")).to_contain_text("Historical backtests are contaminated")
    expect(page.locator(".window[aria-current=true]")).to_have_text("5d")
    expect(page.locator("#headline .stat")).to_have_count(4)
    expect(page.locator("#headline")).to_contain_text("37")   # 36 + the XSS row; shadow excluded

    expect(page.locator("#curve svg polyline.curve-line")).to_have_count(1)
    expect(page.locator("#curve .curve-final")).not_to_be_empty()

    chatgpt = page.locator('#by-provider tr[data-group="chatgpt:gpt-6.1-sol"]')
    expect(chatgpt.locator('[data-cell="n"]')).to_have_text("24")
    expect(chatgpt).not_to_have_class("grow grow-weak")     # 24 >= 20: significant
    expect(chatgpt).not_to_contain_text("not significant")
    opus = page.locator('#by-provider tr[data-group="claude_code:opus"]')
    expect(opus).to_have_class("grow grow-weak")            # 12 < 20
    expect(opus).to_contain_text("not significant")
    expect(page.locator("#by-class tbody tr")).to_have_count(3)
    expect(page.locator("#by-rating tbody tr")).to_have_count(3)
    width = chatgpt.locator(".bar-hit .bar-fill").evaluate("e => e.getBoundingClientRect().width")
    assert width > 0

    expect(page.locator("#by-provider")).not_to_contain_text("grok_build")   # shadow stays out of main stats
    # T5.7: the A/B card counts PAIRS only (same run, ticker and date): 1 of the 4 shadow rows pairs a main call
    expect(page.locator('#ab [data-cell="pairs"]')).to_contain_text("1 paired decision")
    expect(page.locator("#ab")).to_contain_text("not significant")
    expect(page.locator('#ab [data-cell="agree"]')).not_to_be_empty()

    expect(page.locator("#latest tbody tr")).to_have_count(20)
    expect(page.locator("#latest tbody tr").first.locator("a").first).to_have_attribute("href", "/tickers/XSS")

    assert_clean(seen)
    page.screenshot(path=str(screenshots / "accuracy.png"), full_page=True)


def test_horizon_switcher_and_xss_is_inert(page: Page, site):
    seen = watch(page)
    page.goto(site[0] + "/accuracy", wait_until="networkidle")
    page.get_by_role("link", name="20d").click()
    expect(page).to_have_url(site[0] + "/accuracy?horizon=20")
    expect(page.locator("#headline")).to_contain_text("12")
    page.goto(site[0] + "/accuracy?horizon=5", wait_until="networkidle")
    expect(page.locator("#by-provider")).to_contain_text("<img src=x onerror=alert(1)>:m")   # shown as text
    expect(page.locator("#by-provider img")).to_have_count(0)
    assert_clean(seen)


def test_empty_state(page: Page, site):
    seen = watch(page)
    page.goto(site[1] + "/accuracy?horizon=1", wait_until="networkidle")
    expect(page.locator(".empty")).to_contain_text("tradingagents settle")
    expect(page.locator("#forward-note")).to_be_visible()
    assert_clean(seen)


def test_invalid_horizon_shows_a_styled_422(page: Page, site):
    response = page.goto(site[0] + "/accuracy?horizon=7")
    assert response.status == 422
    expect(page.get_by_role("heading", name="Invalid horizon")).to_be_visible()


@pytest.mark.parametrize("width", [1280, 1920])
def test_no_horizontal_scroll_at_design_widths(page: Page, site, width):
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(site[0] + "/accuracy", wait_until="networkidle")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
