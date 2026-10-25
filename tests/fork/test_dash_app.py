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
    assert "No health snapshot yet" in body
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
    assert "stale-note" not in body   # snapshot is 5 minutes old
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
    assert 'id="stale-note"' in body and "7h old" in body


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
        assert h["referrer-policy"] == "no-referrer"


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
