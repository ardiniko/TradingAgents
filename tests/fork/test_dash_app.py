"""T4.1 dashboard skeleton: home page, security headers, Host check, XSS, loopback-only CLI."""

import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta

import pytest
import typer
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from tradingagents.fork import health, store
from tradingagents.fork.dashboard import cli as dash_cli
from tradingagents.fork.dashboard.app import (
    CSP,
    age,
    clip,
    create_app,
    host_allowed,
    rating_tone,
    sparkpoints,
)

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)


def iso(delta: timedelta) -> str:
    return (NOW + delta).strftime("%Y-%m-%dT%H:%M:%S")


@pytest.fixture
def paths(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    return tmp_path / "decisions.db", home


@pytest.fixture
def client_for(paths):
    db, home = paths

    def make(host="127.0.0.1", raise_exc=True):
        app = create_app(db_path=db, fork_home=home, results_dir=home / "logs", now=lambda: NOW)
        return TestClient(app, base_url=f"http://{host}", raise_server_exceptions=raise_exc)

    return make


@pytest.fixture
def client(client_for):
    return client_for()


def doctor_report(grok_expires):
    row = {"cli_path": "/x", "version": "1.0.70", "logged_in": True, "expires_at": None, "error_category": None}
    return {"ok": True, "warnings": [], "subscriptions": {
        "chatgpt": {**row, "version": None}, "claude": {**row, "version": "2.1.310"},
        "grok": {**row, "expires_at": grok_expires}}}


@pytest.fixture
def seeded(paths):
    db, home = paths
    (home / "watchlist.toml").write_text('symbols = ["NVDA", "AAPL", "BTC-USD", "MSFT"]\n')
    conn = store.connect(db)
    daily = store.start_run(conn, "daily", "timer", started_at=iso(-timedelta(hours=5)))
    store.finish_run(conn, daily, "ok", finished_at=iso(-timedelta(hours=4, minutes=40)))
    failed = store.start_run(conn, "analysis", "cli", started_at=iso(-timedelta(hours=3)))
    store.finish_run(conn, failed, "failed", error_category="timeout", finished_at=iso(-timedelta(hours=2, minutes=59)))
    store.start_run(conn, "scan", "dashboard", started_at=iso(-timedelta(minutes=2)))
    store.add_decision(conn, run_id=daily, ticker="NVDA", trade_date="2026-10-26", rating="Buy",
                       thesis="Datacentre demand outruns supply.", decided_at=iso(-timedelta(hours=5)))
    store.add_decision(conn, run_id=daily, ticker="AAPL", trade_date="2026-10-26", rating="Hold",
                       thesis="Fairly priced.", degraded_flags=["x_unavailable"], decided_at=iso(-timedelta(hours=5)))
    store.add_decision(conn, run_id=daily, ticker="BTC-USD", trade_date="2026-10-26", rating="Underweight",
                       thesis="Funding is stretched.", decided_at=iso(-timedelta(hours=5)))
    store.add_scan(conn, {
        "generated_at": iso(-timedelta(hours=6)), "top": 5, "degraded": True,
        "degraded_reasons": {"grok_x": "quota"}, "sources": {},
        "rows": [{"position": i + 1, "symbol": s, "sources": ["apewisdom", "grok_x"][: 1 + i % 2],
                  "mentions": 100 - i, "score": 0.9 - i / 10}
                 for i, s in enumerate(["GME", "TSLA", "PLTR", "SOFI", "HOOD", "AMC"])]})
    health.snapshot(conn, now=NOW - timedelta(minutes=5),
                    collector=lambda live=False: doctor_report((NOW + timedelta(hours=20)).isoformat()))
    conn.close()
    return db, home


# --- home page -----------------------------------------------------------------------------------

def test_home_empty_db_shows_every_empty_state(client):
    r = client.get("/")
    assert r.status_code == 200
    body = r.text
    assert "No health snapshot recorded yet" in body
    assert "No symbols on the watchlist" in body
    assert "No scans yet" in body
    assert "No runs recorded" in body
    assert body.count("pill-dot") == 3
    for label in ("Runs", "Scans", "Usage", "Jobs", "Health", "Accuracy"):
        assert f">{label}</a>" in body


def test_home_seeded(seeded, client):
    body = client.get("/").text
    assert "tone-pos" in body and "tone-warn" in body and "tone-neg" in body
    # watchlist: one card per symbol, ratings, links, degraded flag, no-decision card
    assert len(re.findall(r'class="tile ', body)) == 4
    for sym in ("NVDA", "AAPL", "BTC-USD", "MSFT"):
        assert f'href="/tickers/{sym}"' in body
    assert "Datacentre demand outruns supply." in body
    assert "x_unavailable" in body and ">degraded<" in body
    assert "No decision yet" in body
    assert 'data-sparkline="NVDA"' in body
    # health strip
    assert ">chatgpt<" in body and ">claude<" in body and ">grok<" in body
    assert "v2.1.310" in body
    assert 'id="grok-expiry"' in body and "fact-alert" in body   # 20h left: inside the 48h window
    assert "5h ago" in body   # last daily run
    assert "old." not in body   # snapshot is 5 minutes old: no stale banner
    # scan top 5 only, degraded notice
    assert "GME" in body and "HOOD" in body and "AMC" not in body
    assert "Degraded scan: quota" in body
    # runs: statuses
    assert ">failed<" in body and ">ok<" in body and ">running<" in body


def test_grok_far_from_expiry_is_not_an_alert(paths, client):
    db, _ = paths
    conn = store.connect(db)
    health.snapshot(conn, now=NOW, collector=lambda live=False: doctor_report((NOW + timedelta(days=9)).isoformat()))
    conn.close()
    body = client.get("/").text
    assert "9d" in body and "fact-alert" not in body


def test_stale_snapshot_note(paths, client):
    db, _ = paths
    conn = store.connect(db)
    health.snapshot(conn, now=NOW - timedelta(hours=7),
                    collector=lambda live=False: doctor_report((NOW + timedelta(days=9)).isoformat()))
    conn.close()
    body = client.get("/").text
    assert 'id="health-banner"' in body and "7h old" in body


def test_unknown_page_is_a_styled_404_with_headers(client):
    r = client.get("/no-such-page")
    assert r.status_code == 404
    assert "Page not found" in r.text
    assert r.headers["content-security-policy"] == CSP


def test_broken_store_row_gives_error_page_not_traceback(paths, client_for):
    db, _ = paths
    db.write_bytes(b"this is not a sqlite database at all" * 40)
    r = client_for(raise_exc=False).get("/")
    assert r.status_code == 500
    assert "Traceback" not in r.text and "Something broke" in r.text
    assert "default-src 'self'" in r.headers["content-security-policy"]


# --- security --------------------------------------------------------------------------------------

def test_security_headers_on_every_response(seeded, client):
    for path in ("/", "/static/app.css", "/static/vendor/htmx.min.js", "/nope"):
        h = client.get(path).headers
        assert h["content-security-policy"] == (
            "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; frame-ancestors 'none'")
        assert h["x-content-type-options"] == "nosniff"
        assert h["referrer-policy"] == "same-origin"


@pytest.mark.parametrize("host", ["evil.example", "127.0.0.1.evil.com", "0.0.0.0", "192.168.1.5:8765",
                                  "localhost.evil.com", "", "[::1]:99999"])
def test_foreign_host_header_rejected(client, host):
    r = client.get("/", headers={"host": host})
    assert r.status_code == 400
    assert "default-src 'self'" in r.headers["content-security-policy"]


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "127.0.0.1:8765", "LOCALHOST:3000"])
def test_loopback_host_headers_allowed(client, host):
    assert client.get("/", headers={"host": host}).status_code == 200


def test_host_allowed_unit():
    assert host_allowed("localhost:1") and not host_allowed("localhost:0") and not host_allowed(None)


def test_jinja_autoescape_on_and_thesis_is_escaped(paths, client):
    db, home = paths
    (home / "watchlist.toml").write_text('symbols = ["NVDA"]\n')
    conn = store.connect(db)
    run = store.start_run(conn, "analysis", "cli")
    payload = '<script>alert("pwn")</script><img src=x onerror=alert(1)>'
    store.add_decision(conn, run_id=run, ticker="NVDA", trade_date="2026-10-26", rating="Buy", thesis=payload,
                       degraded_flags=['"><script>x</script>'])
    store.add_scan(conn, {"rows": [{"symbol": "<b>X</b>", "sources": ["<i>s</i>"]}], "degraded": True,
                          "degraded_reasons": {"a": "<script>r</script>"}})
    conn.close()
    assert client.app.state.templates.autoescape is True
    body = client.get("/").text
    assert "<script>alert" not in body and "<img src=x" not in body
    assert "&lt;script&gt;alert" in body
    assert "<b>X</b>" not in body and "&lt;b&gt;X&lt;/b&gt;" in body
    assert "<script>r</script>" not in body and "<script>x</script>" not in body
    # the only script on the page is the vendored htmx, with defer
    assert re.findall(r"<script\b[^>]*>", body) == ['<script src="/static/vendor/htmx.min.js" defer>']
    assert "style=" not in body   # CSP forbids inline styles


def test_symbol_in_watchlist_url_is_encoded(paths, client):
    _, home = paths
    # the watchlist reader (fork.watchlist, T3.5) validates symbols strictly: "A B" is dropped
    (home / "watchlist.toml").write_text('symbols = ["^GSPC", "A B"]\n')
    body = client.get("/").text
    assert 'href="/tickers/%5EGSPC"' in body
    assert "A B" not in body and "A%20B" not in body


# --- assets ------------------------------------------------------------------------------------------

def test_vendored_assets_and_no_external_urls(client):
    htmx = client.get("/static/vendor/htmx.min.js")
    assert htmx.status_code == 200 and htmx.text.startswith("/*! htmx 2.0.4")
    assert 'version:"2.0.4"' in htmx.text
    assert "Zero-Clause BSD" in client.get("/static/vendor/htmx.LICENSE").text
    css = client.get("/static/app.css").text
    assert not re.search(r"https?://", css)
    for font in ("jetbrains-mono-400", "jetbrains-mono-700", "hanken-grotesk-400", "hanken-grotesk-600"):
        assert client.get(f"/static/fonts/{font}.woff2").status_code == 200
    html = client.get("/").text
    assert not re.search(r"""(?:src|href)=["']https?://""", html)


def test_static_path_traversal_blocked(client):
    assert client.get("/static/../app.py").status_code == 404
    assert client.get("/static/%2e%2e/app.py").status_code == 404


# --- helpers -------------------------------------------------------------------------------------------

def test_helpers():
    assert [rating_tone(r) for r in ("Buy", "overweight", "Hold", "SELL", "Underweight", None, "?")] == [
        "pos", "pos", "warn", "neg", "neg", "mute", "mute"]
    assert age(iso(-timedelta(hours=3)), NOW) == "3h ago" and age("garbage", NOW) == "—"
    assert sparkpoints([1]) == "" and sparkpoints([1, "x", None, float("nan")]) == ""
    assert sparkpoints([1, 2, 3]).count(",") == 3
    assert len(clip("a " * 500, 50)) == 50


# --- CLI -------------------------------------------------------------------------------------------------

def cli_app():
    app = typer.Typer()
    dash_cli.register(app)

    @app.command()
    def other() -> None: ...   # a single-command Typer app has no subcommand names
    return app


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.9", "::", "example.com", ""])
def test_cli_refuses_non_loopback(monkeypatch, host):
    called = []
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: called.append(k))
    result = CliRunner().invoke(cli_app(), ["dashboard", "--host", host])
    assert result.exit_code == 2 and not called
    assert "Refusing to bind" in result.output


def test_cli_serves_loopback_with_defaults(monkeypatch):
    called = []
    monkeypatch.setattr("uvicorn.run", lambda app, **k: called.append((app, k)))
    result = CliRunner().invoke(cli_app(), ["dashboard"])
    assert result.exit_code == 0
    (app, kw), = called
    assert kw["host"] == "127.0.0.1" and kw["port"] == 8765 and app.title.startswith("TradingAgents")


def test_python_dash_m_refuses_non_loopback():
    proc = subprocess.run([sys.executable, "-m", "tradingagents.fork.dashboard", "--host", "0.0.0.0"],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 2 and "Refusing to bind" in proc.stderr


# --- T4.8: connection threading, banner, sparklines, digests, worker boot, contrast -----------------

def test_conn_dependency_survives_cross_thread_use(seeded, client_for):
    """Regression: the connection is created, used and closed on different threadpool threads."""
    from concurrent.futures import ThreadPoolExecutor

    routes = ["/", "/runs", "/reports", "/scans", "/usage", "/jobs", "/health", "/tickers/NVDA"]
    app_client = client_for(raise_exc=False)
    with app_client:   # one shared app; each worker thread sends its own requests
        def hit(i: int) -> int:
            return app_client.get(routes[i % len(routes)]).status_code

        with ThreadPoolExecutor(max_workers=24) as pool:
            codes = list(pool.map(hit, range(320)))
    assert len(codes) == 320
    assert [c for c in codes if c >= 500] == []


def test_get_conn_connection_is_usable_from_another_thread(paths):
    import threading

    from tradingagents.fork.dashboard.app import get_conn

    db, home = paths
    app = create_app(db_path=db, fork_home=home, results_dir=home / "logs", now=lambda: NOW)
    gen = get_conn(type("R", (), {"app": app})())
    conn = next(gen)
    box = []
    t = threading.Thread(target=lambda: box.append(conn.execute("select 1").fetchone()[0]))
    t.start()
    t.join()
    assert box == [1]
    with pytest.raises(StopIteration):
        next(gen)


def test_home_banner_is_the_health_page_banner(seeded, client, monkeypatch):
    from tradingagents.fork.dashboard.routes import health as health_routes

    seen = []
    monkeypatch.setattr(health_routes, "health_banner",
                        lambda snap, now: seen.append((snap, now)) or [("neg", "Probe banner text")])
    body = client.get("/").text
    assert 'id="health-banner"' in body and "Probe banner text" in body
    assert seen and seen[0][0].subscriptions and seen[0][1] == NOW


def test_home_sparklines_come_from_the_price_cache(seeded, client, monkeypatch):
    from tradingagents.fork.dashboard import prices

    calls = []

    def fake(symbol, start, end, **kw):
        calls.append((symbol, start, end, kw))
        bars = tuple({"time": f"2026-10-2{i}", "close": c} for i, c in enumerate([100.0, 101.0, 103.02]))
        return prices.PriceResult(symbol, bars if symbol == "NVDA" else ())

    monkeypatch.setattr(prices, "ohlcv", fake)
    body = client.get("/").text
    _, home = seeded
    assert {c[0] for c in calls} == {"NVDA", "AAPL", "BTC-USD", "MSFT"}
    assert all(c[3]["allow_fetch"] is False and c[3]["now"] == NOW
               and c[3]["cache_dir"] == prices.default_cache_dir(home) for c in calls)
    nvda = body.split('data-symbol="NVDA"')[1].split("</li>")[0]
    assert "<polyline" in nvda and "103.02" in nvda and "+2.00%" in nvda
    assert 'href="/tickers/NVDA/detail"' in nvda and 'href="/tickers/NVDA"' in nvda
    aapl = body.split('data-symbol="AAPL"')[1].split("</li>")[0]
    # T4.15: a cold card is a lazy htmx element, not a dead "no prices"
    assert "<polyline" not in aapl and 'hx-get="/fragments/home-price/AAPL"' in aapl


def test_home_no_price_cache_state_and_real_cache(seeded, client):
    from tradingagents.fork.dashboard import prices

    _, home = seeded
    assert "No price cache yet" in client.get("/").text
    start = NOW.date() - timedelta(days=40)
    bars = [{"time": (start + timedelta(days=i)).isoformat(), "open": 10 + i, "high": 12 + i, "low": 9 + i,
             "close": 10.5 + i} for i in range(40)]
    prices.write_cache(prices.default_cache_dir(home), "NVDA", bars, start, NOW.date(), fetched_at=NOW)
    body = client.get("/").text
    assert "No price cache yet" not in body
    assert "<polyline" in body.split('data-symbol="NVDA"')[1].split("</li>")[0]


def _write_digest(home, day="2026-10-26"):
    d = home / "digests"
    d.mkdir(exist_ok=True)
    (d / f"{day}.md").write_text("# Digest\n")
    (d / f"{day}.html").write_text("<html><body>Digest</body></html>")
    return d


def test_digest_link_and_safe_route(seeded, client):
    db, home = seeded
    assert "none yet" in client.get("/").text
    d = _write_digest(home)
    conn = store.connect(db)
    store.add_digest(conn, day="2026-10-26", md_path=str(d / "2026-10-26.md"), html_path=str(d / "2026-10-26.html"))
    conn.close()
    assert 'href="/digests/2026-10-26.html"' in client.get("/").text
    r = client.get("/digests/2026-10-26.md")
    assert r.status_code == 200 and r.text.startswith("# Digest") and r.headers["content-type"].startswith("text/plain")
    h = client.get("/digests/2026-10-26.html")
    assert h.status_code == 200 and "script-src" not in h.headers["content-security-policy"]
    assert "sandbox" in h.headers["content-security-policy"]


def test_digest_route_blocks_traversal_and_foreign_files(seeded, client):
    _, home = seeded
    _write_digest(home)
    (home / "secret.md").write_text("secret")
    (home / "digests" / "notes.md").write_text("not a digest name")
    for bad in ("..%2Fsecret.md", "%2e%2e%2fsecret.md", "..%5Csecret.md", "notes.md", "2026-10-26.txt",
                "2026-10-27.md", "%2Fetc%2Fpasswd", "2026-10-26.md%00.png"):
        assert client.get(f"/digests/{bad}").status_code == 404, bad
    assert client.get("/digests/../secret.md").status_code == 404


def test_digest_symlink_escape_is_refused(seeded, client):
    _, home = seeded
    d = _write_digest(home)
    (home / "outside.md").write_text("outside")
    (d / "2026-10-30.md").symlink_to(home / "outside.md")
    assert client.get("/digests/2026-10-30.md").status_code == 404


def test_worker_starts_at_boot_when_autostart_is_on(paths, monkeypatch):
    from tradingagents.fork.dashboard.routes import jobs as job_routes

    db, home = paths
    started = []

    class FakeWorker:
        def __init__(self, *a, **k): ...
        def start(self): started.append(1)
        def stop(self, *a, **k): started.append("stop")

    monkeypatch.setattr(job_routes.jobs_mod, "Worker", FakeWorker)
    monkeypatch.setattr(job_routes, "AUTOSTART", True)
    monkeypatch.setenv("TRADINGAGENTS_DASHBOARD_JOBS", "1")
    app = create_app(db_path=db, fork_home=home, results_dir=home / "logs", now=lambda: NOW)
    with TestClient(app):
        assert started == [1]   # before any request to /jobs
    assert started == [1, "stop"]
    monkeypatch.setattr(job_routes, "AUTOSTART", False)
    started.clear()
    with TestClient(create_app(db_path=db, fork_home=home, results_dir=home / "logs", now=lambda: NOW)):
        assert started == []


def test_nav_lists_every_page(client):
    body = client.get("/").text
    for label, href in [("Overview", "/"), ("Runs", "/runs"), ("Reports", "/reports"), ("Scans", "/scans"),
                        ("Usage", "/usage"), ("Jobs", "/jobs"), ("Health", "/health"), ("Accuracy", "/accuracy")]:
        assert f'<a href="{href}"' in body and f">{label}</a>" in body


def _luminance(hex_colour: str) -> float:
    ch = [int(hex_colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in ch]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast(a: str, b: str) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_palette_text_meets_wcag_aa(client):
    css = client.get("/static/app.css").text
    tokens = dict(re.findall(r"--([a-z0-9-]+):\s*(#[0-9a-fA-F]{6})", css))
    surfaces = ["ink", "panel", "panel-2"]
    for fg in ("text", "text-dim", "text-faint", "ice", "pos", "warn", "neg", "info", "mute"):
        for bg in surfaces:
            assert _contrast(tokens[fg], tokens[bg]) >= 4.5, (fg, bg, _contrast(tokens[fg], tokens[bg]))
    for tone in ("pos", "warn", "neg", "info", "mute"):   # badge text on its own tinted background
        assert _contrast(tokens[tone], tokens[f"{tone}-bg"]) >= 4.5, tone
    assert ":focus-visible" in css
