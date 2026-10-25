"""T4.4 health page: detail, untested versions, /api/health, banner logic, guarded refresh."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from tradingagents.fork import doctor, health, store
from tradingagents.fork.dashboard.app import create_app
from tradingagents.fork.dashboard.routes import health as health_routes
from tradingagents.fork.dashboard.routes.health import health_banner

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)   # a Monday


def iso(delta: timedelta) -> str:
    return (NOW + delta).strftime("%Y-%m-%dT%H:%M:%S")


def report(*, grok_expires=None, claude_ver=doctor.TESTED_CLAUDE_VERSION, grok_ver=doctor.TESTED_GROK_VERSION,
           claude_ok=True, warnings=()):
    row = {"cli_path": "/x", "logged_in": True, "expires_at": None, "error_category": None}
    return {"ok": True, "warnings": list(warnings), "subscriptions": {
        "chatgpt": {**row, "version": None},
        "claude": {**row, "version": claude_ver, "logged_in": claude_ok,
                   "error_category": None if claude_ok else "not_logged_in"},
        "grok": {**row, "version": grok_ver, "expires_at": grok_expires}}}


def snap_at(conn, when, **kw):
    return health.snapshot(conn, collector=lambda live=False: report(**kw), now=when)


@pytest.fixture
def db(tmp_path):
    return tmp_path / "decisions.db"


@pytest.fixture
def conn(db):
    c = store.connect(db)
    yield c
    c.close()


@pytest.fixture(autouse=True)
def _no_real_doctor(monkeypatch):
    monkeypatch.setattr(health_routes, "COLLECTOR", lambda live=False: report())


@pytest.fixture
def make_client(db, tmp_path):
    clock = {"now": NOW}

    def make():
        app = create_app(db_path=db, fork_home=tmp_path / "home", results_dir=tmp_path / "r",
                         now=lambda: clock["now"])
        c = TestClient(app, base_url="http://127.0.0.1")
        c.clock = clock
        return c

    return make


@pytest.fixture
def client(make_client):
    return make_client()


# --- banner ---------------------------------------------------------------------------------

def daily(conn, hours_ago):
    run = store.start_run(conn, "daily", "timer", started_at=iso(-timedelta(hours=hours_ago)))
    store.finish_run(conn, run, "ok", finished_at=iso(-timedelta(hours=hours_ago)))


def test_banner_no_snapshot(conn):
    items = health_banner(None, NOW)
    assert items and items[0][0] == "warn" and "No health snapshot" in items[0][1]


def test_banner_clean_snapshot_is_empty(conn):
    daily(conn, 6)
    snap = snap_at(conn, NOW - timedelta(minutes=5))
    assert health_banner(health.latest(conn), NOW) == []
    assert snap.overall_ok


def test_banner_grok_expiring_and_expired(conn):
    daily(conn, 6)
    snap_at(conn, NOW, grok_expires=(NOW + timedelta(hours=30)).isoformat())
    items = health_banner(health.latest(conn), NOW)
    assert ("warn", "Grok login expires in 30h") in items
    snap_at(conn, NOW + timedelta(minutes=1), grok_expires=(NOW - timedelta(hours=1)).isoformat())
    items = health_banner(health.latest(conn), NOW + timedelta(minutes=1))
    assert any(t == "neg" and "expired" in text for t, text in items)
    snap_at(conn, NOW + timedelta(minutes=2), grok_expires=(NOW + timedelta(days=9)).isoformat())
    assert not any("Grok" in text for _, text in health_banner(health.latest(conn), NOW + timedelta(minutes=2)))


def test_banner_subscription_not_ok(conn):
    daily(conn, 6)
    snap_at(conn, NOW, claude_ok=False)
    items = health_banner(health.latest(conn), NOW)
    assert ("neg", "claude is not ok: not logged in") in items


def test_banner_daily_older_than_one_trading_day(conn):
    # Monday noon now. Friday 07:00 run: only Monday has passed since -> fine.
    snap_at(conn, NOW)
    run = store.start_run(conn, "daily", "timer", started_at="2026-10-23T07:00:00")
    store.finish_run(conn, run, "ok", finished_at="2026-10-23T07:30:00")
    assert not [x for x in health_banner(health.latest(conn), NOW) if "daily" in x[1].lower()]
    # Wednesday noon: Tue and Wed missed since Friday -> flagged
    late = NOW + timedelta(days=2)
    snap_at(conn, late)
    items = health_banner(health.latest(conn), late)
    assert any(t == "warn" and "daily run" in text.lower() for t, text in items)


def test_banner_no_daily_run_ever(conn):
    snap_at(conn, NOW)
    assert any("daily run" in text.lower() for _, text in health_banner(health.latest(conn), NOW))


def test_banner_stale_snapshot(conn):
    daily(conn, 6)
    snap_at(conn, NOW - timedelta(hours=3))
    items = health_banner(health.latest(conn), NOW)
    assert ("warn", "Health snapshot is 3h old.") in items


def test_banner_untested_cli_version(conn):
    daily(conn, 6)
    snap_at(conn, NOW, claude_ver="9.9.9")
    items = health_banner(health.latest(conn), NOW)
    assert any("claude" in text and "9.9.9" in text and "untested" in text for _, text in items)


# --- page + api -----------------------------------------------------------------------------

def test_health_page_empty_state(client):
    html = client.get("/health").text
    assert "No health snapshot yet" in html and 'hx-post="/health/refresh"' in html
    assert client.get("/api/health").json() == {"snapshot": None, "stale": True, "banner": [
        {"tone": "warn", "text": "No health snapshot recorded yet. Press Refresh to take one."}]}


def test_health_page_detail(client, conn):
    daily(conn, 6)
    snap_at(conn, NOW - timedelta(minutes=2), claude_ver="9.9.9", grok_expires=(NOW + timedelta(hours=30)).isoformat(),
            warnings=[{"category": "api_key_in_environment", "names": ["XAI_API_KEY"]}])
    html = client.get("/health").text
    for text in ("chatgpt", "claude", "grok", "9.9.9", "untested", "1.0.70", "expires in 30h",
                 "idle", "6h ago", "XAI_API_KEY"):
        assert text in html, text
    assert doctor.TESTED_CLAUDE_VERSION in html            # the pin is shown next to the odd version
    assert "Refresh" in html and 'style="' not in html


def test_health_page_history_lists_last_20(client, conn):
    for i in range(25):
        snap_at(conn, NOW - timedelta(hours=i + 1))
    html = client.get("/health").text
    assert html.count('class="hist-row') == 20


def test_health_page_shows_error_category_and_stale_notice(client, conn):
    daily(conn, 6)
    snap_at(conn, NOW - timedelta(hours=5), claude_ok=False)
    html = client.get("/health").text
    assert "not logged in" in html
    assert "Health snapshot is 5h old" in html


def test_api_health_json_has_snapshot_stale_and_no_secrets(client, conn):
    daily(conn, 6)
    snap_at(conn, NOW - timedelta(hours=2), grok_expires=(NOW + timedelta(hours=10)).isoformat())
    res = client.get("/api/health")
    assert res.status_code == 200 and res.headers["content-type"].startswith("application/json")
    data = res.json()
    assert data["stale"] is True
    assert data["snapshot"]["subscriptions"]["grok"]["version"] == "1.0.70"
    assert data["snapshot"]["taken_at"] == iso(-timedelta(hours=2))
    flat = res.text.lower()
    for forbidden in ("token", "secret", "password", "cli_path", "/x"):
        assert forbidden not in flat
    assert any("Grok" in item["text"] for item in data["banner"])


# --- refresh --------------------------------------------------------------------------------

def test_refresh_requires_a_local_origin(client, db):
    for origin in ("http://evil.example", "https://127.0.0.1.evil.example", "null", "http://127.0.0.1:1"):
        res = client.post("/health/refresh", headers={"Origin": origin})
        assert res.status_code == 403, origin
    conn = store.connect(db)
    assert store.latest_health(conn) is None   # nothing was taken
    conn.close()


def test_refresh_rejects_cross_site_fetch_metadata(client):
    res = client.post("/health/refresh", headers={"Sec-Fetch-Site": "cross-site"})
    assert res.status_code == 403


def test_refresh_foreign_host_is_refused_by_middleware(db, tmp_path):
    app = create_app(db_path=db, fork_home=tmp_path / "h", now=lambda: NOW)
    c = TestClient(app, base_url="http://evil.example")
    assert c.post("/health/refresh", headers={"Origin": "http://evil.example"}).status_code == 400


def test_refresh_takes_snapshot_and_swaps_panel(client, db, monkeypatch):
    monkeypatch.setattr(health_routes, "COLLECTOR", lambda live=False: report(claude_ver="7.7.7"))
    res = client.post("/health/refresh", headers={"Origin": "http://127.0.0.1", "HX-Request": "true"})
    assert res.status_code == 200
    assert 'id="health-panel"' in res.text and "<html" not in res.text   # a fragment, not a page
    assert "7.7.7" in res.text
    conn = store.connect(db)
    assert store.latest_health(conn) is not None
    conn.close()


def test_refresh_without_origin_header_works_for_non_browser_clients(client):
    assert client.post("/health/refresh").status_code == 200


def test_refresh_is_debounced_to_one_per_30_seconds(client, db, monkeypatch):
    calls = []
    monkeypatch.setattr(health_routes, "COLLECTOR", lambda live=False: calls.append(1) or report())
    assert client.post("/health/refresh").status_code == 200
    client.clock["now"] = NOW + timedelta(seconds=10)
    again = client.post("/health/refresh")
    assert again.status_code == 200 and "wait" in again.text.lower()
    assert len(calls) == 1
    client.clock["now"] = NOW + timedelta(seconds=31)
    assert client.post("/health/refresh").status_code == 200
    assert len(calls) == 2


def test_refresh_survives_collector_failure(client, monkeypatch):
    def boom(live=False):
        raise RuntimeError("secret-token-abc")
    monkeypatch.setattr(health_routes, "COLLECTOR", boom)
    res = client.post("/health/refresh")
    assert res.status_code == 200 and "secret-token-abc" not in res.text


def test_get_on_refresh_is_not_allowed(client):
    assert client.get("/health/refresh").status_code == 405
