"""Web E2E harness: the real dashboard on a free loopback port, a seeded tmp DB, system Chrome.

Reusable by every web test (T4.2+): ``dash`` gives ``.url``, ``.db``, ``.home`` and ``.results``;
``seed_dashboard(db, home)`` fills a DB with fake, public-ticker-only data. Browsers are never
installed: Playwright drives the system Chrome (``channel="chrome"``), headless.
"""

from __future__ import annotations

import math
import os
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import uvicorn

from tradingagents.fork import health, store
from tradingagents.fork.dashboard import prices
from tradingagents.fork.dashboard.app import create_app

SCREENSHOTS = Path(__file__).resolve().parents[3] / "docs" / "screenshots" / "phase-4"
UPDATE_SCREENSHOTS = os.environ.get("UPDATE_SCREENSHOTS") == "1"   # opt-in: refreshes the committed PNGs

WATCHLIST = {
    "NVDA": ("Buy", "Datacentre demand still outruns supply and margins hold; the pullback is an entry, not a warning."),
    "AAPL": ("Hold", "Services growth is steady but the multiple already prices it. Wait for a better entry."),
    "MSFT": ("Overweight", "Copilot attach rates are lifting cloud growth; position size can rise on the next dip."),
    "TSLA": ("Underweight", "Delivery growth is flat while the valuation assumes a robotaxi launch nobody can date."),
    "BTC-USD": ("Sell", "Funding rates are stretched and spot ETF flows turned negative this week."),
    "AMD": ("Buy", "Share gains in accelerators are real; guidance is conservative."),
    "SHOP": ("Hold", None),
    "ASML": (None, None),   # on the watchlist, never analysed
}


@dataclass(frozen=True)
class Dash:
    url: str
    db: Path
    home: Path
    results: Path


def _iso(delta: timedelta) -> str:
    return (datetime.now(UTC) + delta).strftime("%Y-%m-%dT%H:%M:%S")


def _seed_prices(home: Path) -> None:
    """A deterministic fake close series per watchlist symbol, written into the price cache."""
    today = datetime.now(UTC).date()
    start = today - timedelta(days=45)
    for n, symbol in enumerate(s for s, (rating, _) in WATCHLIST.items() if s != "ASML"):
        base = 40 + 37 * n
        drift = (-1) ** n * (0.004 + 0.001 * n)
        bars = []
        for i in range(46):
            close = base * (1 + drift * i) * (1 + 0.018 * math.sin(i / 2.3 + n))
            bars.append({"time": (start + timedelta(days=i)).isoformat(), "open": close * 0.998,
                         "high": close * 1.01, "low": close * 0.99, "close": close, "volume": 1_000_000})
        # the entry claims the Overview card's whole window (today-70d) so seeded cards count as fresh
        prices.write_cache(prices.default_cache_dir(home), symbol, bars, today - timedelta(days=75), today)


def seed_dashboard(db: Path, home: Path) -> None:
    """Fake data only: public tickers, invented theses, no private information."""
    home.mkdir(parents=True, exist_ok=True)
    symbols = ", ".join(f'"{s}"' for s in WATCHLIST)
    (home / "watchlist.toml").write_text(f"symbols = [{symbols}]\n")
    conn = store.connect(db)
    try:
        today = datetime.now(UTC).date().isoformat()
        daily = store.start_run(conn, "daily", "timer", started_at=_iso(-timedelta(hours=6)))
        for ticker, (rating, thesis) in WATCHLIST.items():
            if rating:
                store.add_decision(conn, run_id=daily, ticker=ticker, trade_date=today, rating=rating,
                                   thesis=thesis, degraded_flags=["x_unavailable"] if ticker == "AAPL" else [],
                                   decided_at=_iso(-timedelta(hours=6)))
        store.finish_run(conn, daily, "degraded", finished_at=_iso(-timedelta(hours=5, minutes=31)))
        for hours, kind, trigger, status, mins in [
            (30, "daily", "timer", "ok", 24), (31, "settle", "timer", "ok", 2),
            (52, "scan", "cli", "ok", 4), (54, "analysis", "dashboard", "failed", 1),
            (78, "daily", "timer", "ok", 27),
        ]:
            run = store.start_run(conn, kind, trigger, started_at=_iso(-timedelta(hours=hours)))
            store.finish_run(conn, run, status, error_category="timeout" if status == "failed" else None,
                             finished_at=_iso(-timedelta(hours=hours) + timedelta(minutes=mins)))
        store.start_run(conn, "analysis", "dashboard", started_at=_iso(-timedelta(minutes=3)))
        store.add_scan(conn, {
            "generated_at": _iso(-timedelta(hours=52)), "top": 5, "degraded": True,
            "degraded_reasons": {"grok_x": "quota"}, "sources": {},
            "rows": [{"position": i + 1, "symbol": s, "sources": src, "mentions": m, "score": sc}
                     for i, (s, src, m, sc) in enumerate([
                         ("PLTR", ["apewisdom", "grok_x"], 412, 0.912), ("SOFI", ["apewisdom"], 288, 0.803),
                         ("RKLB", ["apewisdom", "grok_x"], 190, 0.744), ("HOOD", ["grok_x"], 96, 0.621),
                         ("IONQ", ["apewisdom"], 140, 0.55), ("GME", ["apewisdom"], 70, 0.3)])]})
        _seed_prices(home)
        digests = home / "digests"
        digests.mkdir(exist_ok=True)
        (digests / f"{today}.md").write_text("# Daily digest\n\nSeeded fake data.\n")
        (digests / f"{today}.html").write_text("<!doctype html><title>Digest</title><p>Seeded fake data.</p>")
        store.add_digest(conn, day=today, md_path=str(digests / f"{today}.md"),
                         html_path=str(digests / f"{today}.html"), run_id=daily)
        expires = (datetime.now(UTC) + timedelta(hours=30)).isoformat()
        row = {"cli_path": "/x", "version": "1.0.70", "logged_in": True, "expires_at": None, "error_category": None}
        health.snapshot(conn, collector=lambda live=False: {"ok": True, "warnings": [], "subscriptions": {
            "chatgpt": {**row, "version": None}, "claude": {**row, "version": "2.1.310"},
            "grok": {**row, "expires_at": expires}}})
    finally:
        conn.close()


class _Server(uvicorn.Server):
    def install_signal_handlers(self) -> None:   # not on the main thread
        pass


@pytest.fixture(scope="session")
def dash(tmp_path_factory):
    root = tmp_path_factory.mktemp("dash")
    db, home, results = root / "decisions.db", root / "home", root / "results"
    seed_dashboard(db, home)
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))   # bound before the server starts: no free-port race
    port = sock.getsockname()[1]
    server = _Server(uvicorn.Config(create_app(db_path=db, fork_home=home, results_dir=results),
                                    log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("dashboard server did not start")
        time.sleep(0.05)
    yield Dash(f"http://127.0.0.1:{port}", db, home, results)
    server.should_exit = True
    thread.join(timeout=10)
    sock.close()


@pytest.fixture(scope="session")
def browser_type_launch_args(browser_type_launch_args):
    return {**browser_type_launch_args, "channel": "chrome", "headless": True}


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args):
    return {**browser_context_args, "viewport": {"width": 1600, "height": 1000}, "color_scheme": "dark",
            "reduced_motion": "reduce"}


def _tree_state() -> str:
    out = subprocess.run(["git", "status", "--porcelain", "--", str(SCREENSHOTS)], capture_output=True,
                         text=True, cwd=SCREENSHOTS.parents[2], check=False)
    return out.stdout


@pytest.fixture(scope="session", autouse=True)
def _screenshots_tree_unchanged():
    """A normal e2e run must not touch tracked files: compare ``git status`` before and after."""
    before = _tree_state()
    yield
    if not UPDATE_SCREENSHOTS:
        assert _tree_state() == before, "e2e run changed docs/screenshots; use the screenshots fixture"


@pytest.fixture(scope="session")
def screenshots(tmp_path_factory) -> Path:
    """Where web tests write PNGs: docs/screenshots/phase-4 only with UPDATE_SCREENSHOTS=1, else a tmp dir."""
    target = SCREENSHOTS if UPDATE_SCREENSHOTS else tmp_path_factory.mktemp("screenshots")
    target.mkdir(parents=True, exist_ok=True)
    return target
