"""T4.4: scans list/detail and the health page in real (system) Chrome, seeded DB, no external traffic."""

import json
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import pytest
from playwright.sync_api import Page, expect

from tradingagents.fork import health, scan as scan_mod, store
from tradingagents.fork.dashboard.routes import health as health_routes

pytestmark = pytest.mark.e2e

XSS = '<script>window.__pwned = 1</script><img src=x onerror="window.__pwned = 2">'


def _iso(delta: timedelta) -> str:
    return (datetime.now(UTC) + delta).strftime("%Y-%m-%dT%H:%M:%S")


def _row(position, symbol, **over):
    base = {"position": position, "symbol": symbol, "asset_class": "stock", "sources": ["apewisdom"],
            "mentions": 100, "mentions_24h_ago": 60, "mentions_delta": 40, "ape_rank": position,
            "ape_score": 0.5, "x_rank": None, "x_score": 0.0, "score": 0.3, "narrative": ""}
    return {**base, **over}


ROWS = [
    _row(1, "PLTR", sources=["apewisdom", "grok_x"], mentions=412, mentions_24h_ago=300, mentions_delta=112,
         ape_rank=3, x_rank=1, score=0.912, narrative="Earnings week chatter; options flow is lopsided to calls."),
    _row(2, "SOFI", mentions=288, mentions_24h_ago=250, mentions_delta=38, ape_rank=6, score=0.803),
    _row(3, "HYPE", asset_class="unknown", sources=["grok_x"], mentions=0, mentions_24h_ago=None,
         mentions_delta=None, ape_rank=None, x_rank=2, score=0.61, narrative=XSS),
    _row(4, "RKLB", sources=["apewisdom", "grok_x"], mentions=190, mentions_24h_ago=210, mentions_delta=-20,
         ape_rank=9, x_rank=3, score=0.44, narrative="Launch cadence talk."),
    _row(5, "GME", mentions=70, mentions_24h_ago=140, mentions_delta=-70, ape_rank=14, score=-0.31),
]


@pytest.fixture(scope="module")
def seeded(dash):
    """Older scans and snapshots only, so the home page (latest scan / latest snapshot) is unchanged."""
    out = dash.home / "scans"
    out.mkdir(parents=True, exist_ok=True)
    doc = {"ranking": scan_mod.RANKING_FORMULA, "analyses": [
        {"symbol": "HYPE", "status": "skipped", "skipped": "unknown_asset_class"},
        {"symbol": "PLTR", "status": "ok", "returncode": 0}]}
    (out / "2026-10-22T0700.json").write_text(json.dumps(doc))
    (out / "2026-10-22T0700.md").write_text("# Scan\n")
    ids = {}
    conn = store.connect(dash.db)
    try:
        sources = {"apewisdom": {"status": "ok", "reason": None, "wall_ms": 1200, "usage": {}},
                   "stocktwits": scan_mod.STOCKTWITS_NOTE,
                   "grok_x": {"status": "unavailable", "reason": "quota", "wall_ms": 38000,
                              "usage": {"input_tokens": 1800, "output_tokens": 620, "wall_ms": 38000}}}
        ids["rich"] = store.add_scan(
            conn, {"generated_at": _iso(-timedelta(hours=80)), "top": 5, "degraded": True,
                   "degraded_reasons": {"grok_x": "quota"}, "sources": sources, "rows": ROWS},
            md_path=str(out / "2026-10-22T0700.md"), json_path=str(out / "2026-10-22T0700.json"),
            usage={"input_tokens": 1800, "output_tokens": 620, "wall_ms": 38000})
        for i in range(24):   # enough history to paginate
            store.add_scan(conn, {"generated_at": _iso(-timedelta(hours=100 + i * 24)), "top": 5, "sources": {
                "apewisdom": {"status": "ok"}, "stocktwits": scan_mod.STOCKTWITS_NOTE,
                "grok_x": {"status": "ok", "wall_ms": 30000, "usage": {"input_tokens": 900, "output_tokens": 300}}},
                "rows": ROWS[:2]})
        for hours, claude_ok in [(2, True), (5, False), (9, True), (26, True)]:
            when = datetime.now(UTC) - timedelta(hours=hours)
            health.snapshot(conn, now=when, collector=lambda live=False, ok=claude_ok: {
                "ok": ok, "warnings": [], "subscriptions": {
                    "chatgpt": {"version": None, "logged_in": True, "expires_at": None, "error_category": None},
                    "claude": {"version": "2.1.310", "logged_in": ok, "expires_at": None,
                               "error_category": None if ok else "not_logged_in"},
                    "grok": {"version": "1.0.70", "logged_in": True, "expires_at": None, "error_category": None}}})
    finally:
        conn.close()
    return ids


def _watch(page: Page):
    requests, errors = [], []
    page.on("request", lambda r: requests.append(r.url))
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append(str(e)))
    return requests, errors


def _assert_local(requests, errors):
    hosts = {urlparse(u).hostname for u in requests if urlparse(u).scheme in ("http", "https")}
    assert hosts == {"127.0.0.1"}, hosts
    assert not [u for u in requests if urlparse(u).scheme not in ("http", "https", "data")]
    assert errors == []   # includes CSP violations


def test_scans_list(page: Page, dash, seeded, screenshots):
    requests, errors = _watch(page)
    page.goto(dash.url + "/scans", wait_until="networkidle")
    expect(page).to_have_title("Scans / TradingAgents")
    expect(page.locator("nav.nav a[aria-current=page]")).to_have_text("Scans")
    rows = page.locator("#scan-history tbody tr")
    expect(rows).to_have_count(20)
    rich = page.locator(f'tr[data-scan="{seeded["rich"]}"]')
    for pill, state in (("apewisdom", "ok"), ("stocktwits", "not used"), ("grok_x", "unavailable")):
        expect(rich.locator(".pill", has_text=pill).locator(".pill-state")).to_have_text(state)
    expect(rich).to_contain_text("degraded")
    expect(rich).to_contain_text("quota")
    expect(rich).to_contain_text("2.4k tok")
    expect(rich).to_contain_text("38s")
    expect(page.locator("tr[data-scan] .badge", has_text="complete").first).to_be_visible()
    # pill colours carry the status
    colour = lambda state: rich.locator(f".pill:has-text('{state}')").first.evaluate(   # noqa: E731
        "e => getComputedStyle(e.querySelector('.pill-state')).color")
    assert colour("ok") != colour("unavailable")
    # pagination
    expect(page.get_by_role("link", name="Older")).to_be_visible()
    page.get_by_role("link", name="Older").click()
    expect(page).to_have_url(dash.url + "/scans?page=2")
    expect(page.locator("#scan-history tbody tr")).to_have_count(6)   # 26 scans: 20 + 6
    expect(page.get_by_role("link", name="Newer")).to_be_visible()
    _assert_local(requests, errors)
    page.goto(dash.url + "/scans", wait_until="networkidle")
    page.screenshot(path=str(screenshots / "scans.png"), full_page=True)


def test_scan_detail_ranked_table(page: Page, dash, seeded, screenshots):
    requests, errors = _watch(page)
    dialogs = []
    page.on("dialog", lambda d: (dialogs.append(d.message), d.dismiss()))
    page.goto(f"{dash.url}/scans/{seeded['rich']}", wait_until="networkidle")
    expect(page.get_by_role("heading", name="Scan #")).to_be_visible()
    table = page.locator("#ranked tbody tr")
    expect(table).to_have_count(5)
    pltr = page.locator('tr[data-symbol="PLTR"]')
    expect(pltr.locator("a.strong")).to_have_attribute("href", "/tickers/PLTR")
    for text in ("412", "300", "+112", "0.912", "Earnings week chatter"):
        expect(pltr).to_contain_text(text)
    expect(page.locator('tr[data-symbol="GME"]')).to_contain_text("-70")
    expect(page.locator('tr[data-symbol="GME"]')).to_contain_text("-0.310")
    # score bars are SVG with widths from data, no inline style anywhere
    assert page.locator("#ranked svg.bar").count() == 5
    assert page.locator("[style]").count() == 0
    widths = [float(w) for w in page.locator("#ranked rect.bar-fill").evaluate_all("els => els.map(e => e.getAttribute('width'))")]
    assert widths[0] > widths[1] > widths[3] > widths[4] > 0
    # untrusted narrative: shown as text in a quote, never executed
    hype = page.locator('tr[data-symbol="HYPE"]')
    expect(hype.locator("blockquote.quote")).to_contain_text("<script>window.__pwned = 1</script>")
    assert page.locator("#ranked script, #ranked img").count() == 0
    assert page.evaluate("window.__pwned") is None
    assert dialogs == []
    # unknown asset class is marked
    expect(hype.locator(".badge", has_text="unknown class")).to_be_visible()
    expect(page.locator('tr[data-symbol="PLTR"] .badge', has_text="unknown class")).to_have_count(0)
    # formula, sources, usage, files, follow-ups
    expect(page.locator("#ranking-formula")).to_contain_text("score = 0.6*ape + 0.4*x")
    expect(page.locator("#sources")).to_contain_text("quota")
    expect(page.locator("#sources")).to_contain_text("cloudflare_blocked".replace("_", " "))
    expect(page.locator(".scan-stats")).to_contain_text("2.4k tok")
    expect(page.locator("#analyses")).to_contain_text("unknown asset class")
    md = page.get_by_role("link", name="Markdown report")
    expect(md).to_have_attribute("href", f"/scans/{seeded['rich']}/file/md")
    assert page.request.get(dash.url + f"/scans/{seeded['rich']}/file/json").json()["analyses"]
    # symbol link goes to the ticker route
    expect(pltr.locator("a.strong")).to_be_visible()
    _assert_local(requests, errors)
    page.screenshot(path=str(screenshots / "scan.png"), full_page=True)


def test_scan_detail_old_scan_without_source_detail_still_renders(page: Page, dash, seeded):
    page.goto(dash.url + "/scans/1", wait_until="networkidle")   # the T4.1 seed: sources {}
    expect(page.locator("#ranked tbody tr")).to_have_count(6)
    expect(page.locator("#sources")).to_contain_text("No source detail recorded")
    expect(page.locator("#ranking")).to_contain_text("current formula")
    assert page.goto(dash.url + "/scans/99999").status == 404


@pytest.mark.parametrize("path", ["/scans", "/health"])
@pytest.mark.parametrize("width", [1280, 1920])
def test_no_page_level_horizontal_scroll(page: Page, dash, seeded, path, width):
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(dash.url + path, wait_until="networkidle")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.goto(f"{dash.url}/scans/{seeded['rich']}", wait_until="networkidle")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_health_page_and_refresh(page: Page, dash, seeded, screenshots, monkeypatch):
    requests, errors = _watch(page)
    page.goto(dash.url + "/health", wait_until="networkidle")
    expect(page).to_have_title("Health / TradingAgents")
    for name in ("chatgpt", "claude", "grok"):
        expect(page.locator(f'article[data-sub="{name}"]')).to_be_visible()
    grok = page.locator('article[data-sub="grok"]')
    expect(grok).to_contain_text("v1.0.70")
    expect(grok.locator("[data-expiry]")).to_contain_text("in 30h")           # countdown
    expect(page.locator(".health-banner")).to_contain_text("Grok login expires in 30h")   # inside 48h
    expect(page.locator("#run-lock")).to_contain_text("idle")
    expect(page.locator("#last-daily")).to_contain_text("6h ago")
    assert page.locator("#history .hist-row").count() == 5   # seeded now-snapshot + four older
    expect(page.locator('article[data-sub="claude"] .badge', has_text="untested")).to_have_count(0)

    # Refresh through htmx: a grok CLI version that differs from the pin shows as untested
    pin_grok = health_routes.TESTED["grok"]
    expires = (datetime.now(UTC) + timedelta(hours=30)).isoformat()
    row = {"logged_in": True, "expires_at": None, "error_category": None}
    monkeypatch.setattr(health_routes, "COLLECTOR", lambda live=False: {"ok": True, "warnings": [], "subscriptions": {
        "chatgpt": {**row, "version": None}, "claude": {**row, "version": "2.1.310"},
        "grok": {**row, "version": "1.0.99", "expires_at": expires}}})
    page.screenshot(path=str(screenshots / "health.png"), full_page=True)
    page.get_by_role("button", name="Refresh").click()
    untested = page.locator('article[data-sub="grok"] .badge', has_text="untested")
    expect(untested).to_be_visible()
    expect(page.locator('article[data-sub="grok"]')).to_contain_text(f"v{pin_grok}")
    expect(page.locator(".health-banner")).to_contain_text("grok CLI 1.0.99 is untested")
    expect(page.locator("#health-panel .notice", has_text="Snapshot refreshed")).to_be_visible()
    assert page.locator("#history .hist-row").count() == 6
    # a second press inside 30s is debounced, not a second snapshot
    page.get_by_role("button", name="Refresh").click()
    expect(page.locator("#health-panel .notice", has_text="Wait")).to_be_visible()
    assert page.locator("#history .hist-row").count() == 6
    assert page.locator("[style]").count() == 0
    _assert_local(requests, errors)
    page.screenshot(path=str(screenshots / "health-refreshed.png"), full_page=True)


def test_refresh_refuses_foreign_origin_and_get(page: Page, dash, seeded):
    before = page.request.get(dash.url + "/api/health").json()["snapshot"]["taken_at"]
    for headers in ({"Origin": "http://evil.example"}, {"Sec-Fetch-Site": "cross-site"}):
        assert page.request.post(dash.url + "/health/refresh", headers=headers).status == 403
    assert page.request.get(dash.url + "/health/refresh").status == 405
    assert page.request.get(dash.url + "/api/health").json()["snapshot"]["taken_at"] == before


def test_api_health_json(page: Page, dash, seeded):
    res = page.request.get(dash.url + "/api/health")
    assert res.status == 200
    data = res.json()
    assert set(data) == {"snapshot", "stale", "banner"}
    assert data["stale"] is False
    assert {"chatgpt", "claude", "grok"} <= set(data["snapshot"]["subscriptions"])
