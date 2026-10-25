"""T4.6: ticker deep-dive (price chart with decision markers, X and retail sentiment, role breakdown).

* ``GET /tickers/{symbol}/detail``  the page; everything but the chart works without JavaScript.
* ``GET /tickers/{symbol}/ohlcv.json``  bars + decision markers for ``static/js/ticker.js``.

Prices come from ``dashboard.prices`` (server-side fetch, disk cache, never raises). A price failure
is a panel error state, not a 500. All stored text (theses, posts, themes) is untrusted: it reaches
HTML only through Jinja autoescape, and the JS renders it with text nodes. Post links are kept only
when they are plain http(s) URLs.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Iterator
from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from tradingagents.fork import store
from tradingagents.fork.dashboard import prices
from tradingagents.fork.dashboard.app import clip, render
from tradingagents.fork.dashboard.routes import reports as reports_mod, runs as runs_mod
from tradingagents.fork.store.models import RetailPayload, XPayload

router = APIRouter()

SYMBOL_RE = re.compile(r"^[A-Za-z0-9^][A-Za-z0-9.^=-]{0,14}$")   # leading alphanumeric or ^: no "-H", ".."
HISTORY_CAP = 500
HISTORY_SHOWN = 25
MARKER_CAP = 80
TABLE_BARS = 30
DEFAULT_LOOKBACK_DAYS = 200
LEAD_DAYS = 21
MAX_LOOKBACK_DAYS = 365 * 5
SCORE_HISTORY = 14

ERROR_TEXT = {
    "no_data": ("No price history found",
                "Yahoo Finance has no daily bars for this symbol. Check the spelling, or use the Yahoo form of the symbol."),
    "rate_limited": ("Price source is rate limiting",
                     "Yahoo Finance is throttling requests. Reload in a few minutes; cached prices are used when present."),
    "network": ("Price source unreachable",
                "The dashboard could not reach Yahoo Finance. Check the connection and reload."),
    "invalid_symbol": ("Symbol not accepted", "The price source does not accept this symbol."),
    "invalid_range": ("Date range not accepted", "The price range could not be computed."),
    "unavailable": ("Price fetch failed", "The price source returned an error. Reload to try again."),
}
VOLUME_TREND = {"rising": ("up", "rising"), "falling": ("down", "falling"), "flat": ("flat", "flat"),
                "stable": ("flat", "stable")}


# --- helpers ------------------------------------------------------------------------------------------

def _safe_link(url: Any) -> str | None:
    """http(s) only, and nothing a browser could read as another URL (no whitespace or controls)."""
    link = runs_mod._safe_url(url)
    if link is None or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in link) or len(link) > 600:
        return None
    return link


def _latest_x(conn: Any, symbol: str) -> tuple[dict[str, Any] | None, list[float]]:
    rows = conn.execute("SELECT * FROM x_payloads WHERE ticker = ? COLLATE NOCASE "
                        "ORDER BY fetched_at DESC, id DESC LIMIT 60", (symbol,)).fetchall()
    if not rows:
        return None, []
    view = runs_mod._x_view(XPayload.from_row(rows[0]))
    for post in view["posts"]:
        post["url"] = _safe_link(post["url"])
    arrow, label = VOLUME_TREND.get(str(view["trend"] or "").lower(), ("flat", view["trend"] or "unknown"))
    view["trend_arrow"], view["trend_label"] = arrow, label
    scores = []
    for row in reversed([r for r in rows if r["status"] == "ok"][:SCORE_HISTORY]):
        item = runs_mod._number(runs_mod._dict(XPayload.from_row(row).payload).get("score"))
        if item is not None:
            scores.append(item)
    return view, scores


def _latest_retail(conn: Any, symbol: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM retail_payloads WHERE ticker = ? COLLATE NOCASE "
                       "ORDER BY fetched_at DESC, id DESC LIMIT 1", (symbol,)).fetchone()
    return runs_mod._retail_view(RetailPayload.from_row(row)) if row else None


def _window(history: list, today: date) -> tuple[date, date]:
    start = today - timedelta(days=DEFAULT_LOOKBACK_DAYS)
    dates = []
    for d in history:
        try:
            dates.append(date.fromisoformat(str(d.trade_date)[:10]))
        except ValueError:
            continue
    if dates:
        start = min(start, min(dates) - timedelta(days=LEAD_DAYS))
    return max(start, today - timedelta(days=MAX_LOOKBACK_DAYS)), today


def _markers(history: list, bars: tuple[dict, ...]) -> list[dict[str, Any]]:
    """One marker per real (non-shadow) decision, snapped to the last bar on or before its date."""
    if not bars:
        return []
    days = [b["time"] for b in bars]
    out = []
    for d in reversed(history):   # history is newest first; the chart wants oldest first
        if d.shadow:
            continue
        day = str(d.trade_date)[:10]
        if day < days[0]:
            continue
        snapped = max(t for t in days if t <= day)
        out.append({"time": snapped, "date": day, "rating": d.rating, "tone": runs_mod.rating_tone(d.rating),
                    "thesis": clip(d.thesis, 400) if d.thesis else "", "run_id": d.run_id, "decision_id": d.id})
    return out[-MARKER_CAP:]


class _NoPrice(dict):
    """Falsy stand-in for "no bars yet": the template reads ``price.n`` even when ``price`` is falsy."""

    n = 0


def _price_summary(result: prices.PriceResult) -> dict[str, Any] | None:
    if not result.bars:
        return _NoPrice()
    last = result.bars[-1]
    prev = result.bars[-2] if len(result.bars) > 1 else None
    change = (last["close"] / prev["close"] - 1) if prev else None
    return {"close": f"{last['close']:,.2f}", "as_of": last["time"],
            "change": f"{change * 100:+.2f}%" if change is not None else None,
            "tone": "mute" if change is None or change == 0 else ("pos" if change > 0 else "neg"),
            "high": f"{max(b['high'] for b in result.bars):,.2f}", "low": f"{min(b['low'] for b in result.bars):,.2f}",
            "n": len(result.bars), "first": result.bars[0]["time"]}


def _price_state(result: prices.PriceResult, *, cache_only: bool = False) -> dict[str, Any]:
    if cache_only and result.error == "unavailable" and not result.bars:   # cold cache: the chart JS fetches
        return {"state": "loading", "title": "Loading prices", "hint": "", "category": None, "stale": False}
    if result.error and not result.bars:
        title, hint = ERROR_TEXT.get(result.error, ERROR_TEXT["unavailable"])
        return {"state": "error", "title": title, "hint": hint, "category": result.error, "stale": False}
    if result.stale and result.error:
        title, _ = ERROR_TEXT.get(result.error, ERROR_TEXT["unavailable"])
        return {"state": "stale", "title": f"{title}. Showing cached prices from {(result.fetched_at or '')[:10]}.",
                "hint": "", "category": result.error, "stale": True}
    return {"state": "ok", "title": "", "hint": "", "category": None, "stale": False}


def _bar_rows(result: prices.PriceResult) -> list[dict[str, Any]]:
    rows = []
    for b in reversed(result.bars[-TABLE_BARS:]):
        rows.append({"time": b["time"], "open": f"{b['open']:,.2f}", "high": f"{b['high']:,.2f}",
                     "low": f"{b['low']:,.2f}", "close": f"{b['close']:,.2f}", "volume": f"{b['volume']:,.0f}",
                     "tone": "pos" if b["close"] >= b["open"] else "neg"})
    return rows


def _fetch(request: Request, symbol: str, history: list, *, allow_fetch: bool = True) -> prices.PriceResult:
    now = request.app.state.now()
    start, end = _window(history, now.date())
    return prices.ohlcv(symbol, start, end, cache_dir=prices.default_cache_dir(request.app.state.fork_home),
                        now=now, allow_fetch=allow_fetch)


def _not_found(request: Request) -> HTMLResponse:
    return render(request, "error.html", status_code=404, code=404, title="Ticker not found",
                  detail="That is not a valid ticker symbol.")


# --- routes -------------------------------------------------------------------------------------------

@contextlib.contextmanager
def _open(request: Request) -> Iterator[Any]:
    """A store connection opened and closed inside one worker thread.

    These routes do blocking price I/O, so they are plain ``def`` handlers run in the thread pool.
    The shared ``Conn`` dependency opens its connection in one pool thread and the handler may run in
    another, which sqlite3 rejects intermittently; opening here keeps both in the same thread.
    """
    conn = store.connect(request.app.state.db_path)
    try:
        yield conn
    finally:
        conn.close()


@router.get("/tickers/{symbol}/detail", response_class=HTMLResponse)
def ticker_detail(request: Request, symbol: str) -> HTMLResponse:
    if not SYMBOL_RE.match(symbol):
        return _not_found(request)
    with _open(request) as conn:
        return _detail_page(request, conn, symbol.upper())


def _detail_page(request: Request, conn: Any, symbol: str) -> HTMLResponse:
    history = store.ticker_history(conn, symbol, HISTORY_CAP)
    real = [d for d in history if not d.shadow]
    latest = (real or history or [None])[0]
    result = _fetch(request, symbol, history, allow_fetch=False)   # cache only: Yahoo never blocks the page
    x_view, x_scores = _latest_x(conn, symbol)
    latest_view = {**runs_mod._decision_view(latest), "run_id": latest.run_id} if latest else None
    chips = [runs_mod._chip(s) for s in latest.settlements] if latest else []
    rows = []
    for d in history[:HISTORY_SHOWN]:
        rows.append({"id": d.id, "run_id": d.run_id, "trade_date": d.trade_date, "rating": d.rating,
                     "tone": runs_mod.rating_tone(d.rating), "shadow": d.shadow,
                     "thesis": clip(d.thesis, 200) if d.thesis else None,
                     "chips": [runs_mod._chip(s) for s in d.settlements]})
    return render(
        request, "ticker_detail.html", active="home", page_title=f"{symbol} detail", symbol=symbol,
        asset_class=next((d.asset_class for d in history if d.asset_class), None), known=bool(history),
        latest=latest_view, report_ok=bool(latest and reports_mod.report_resolvable(request, latest)),
        price=_price_summary(result), price_state=_price_state(result, cache_only=True),
        bar_rows=_bar_rows(result), n_markers=len(_markers(history, result.bars)),
        x=x_view, x_scores=x_scores, retail=_latest_retail(conn, symbol), chips=chips,
        has_settlements=any(r["chips"] for r in rows), history_rows=rows,
        history_total=len(history), history_more=len(history) > HISTORY_SHOWN, source=result.source)


@router.get("/tickers/{symbol}/ohlcv.json")
def ticker_ohlcv(request: Request, symbol: str) -> JSONResponse:
    if not SYMBOL_RE.match(symbol):
        return JSONResponse({"error": "invalid_symbol", "bars": [], "markers": []}, status_code=404)
    symbol = symbol.upper()
    with _open(request) as conn:
        history = store.ticker_history(conn, symbol, HISTORY_CAP)
    result = _fetch(request, symbol, history)
    state = _price_state(result)
    return JSONResponse({"symbol": symbol, "bars": list(result.bars), "markers": _markers(history, result.bars),
                         "error": result.error, "state": state["state"], "stale": result.stale,
                         "source": result.source, "fetched_at": result.fetched_at},
                        headers={"Cache-Control": "no-store"})
