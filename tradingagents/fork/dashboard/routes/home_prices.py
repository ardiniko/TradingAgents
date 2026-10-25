"""T4.15: ``GET /fragments/home-price/{symbol}``, the lazy price block of a cold Overview card.

The home page itself reads the price cache only. A card with no cached prices carries an htmx
element that calls this fragment on load; it fetches (threadpool, so a sync ``def``) and returns the
same block the page renders inline. Only symbols on the current watchlist are served (else 404).
It never raises: a failure is the "no prices" block with the error category in ``data-error``.
Host-allowlist and cross-site refusal come from ``SecurityMiddleware`` like every other route.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from tradingagents.fork import scan as scan_mod
from tradingagents.fork.dashboard import prices
from tradingagents.fork.dashboard.app import price_view, render

router = APIRouter()
logger = logging.getLogger(__name__)
DAYS = 30


@router.get("/fragments/home-price/{symbol}", response_class=HTMLResponse)
def home_price(request: Request, symbol: str) -> HTMLResponse:
    home = request.app.state.fork_home
    try:
        watched = scan_mod.read_watchlist(home)
    except Exception:
        watched = set()
    name = symbol.upper()
    if name not in watched:
        return render(request, "error.html", status_code=404, code=404, title="Symbol not found",
                      detail="That symbol is not on the watchlist.")
    now = request.app.state.now()
    try:
        today = now.date()
        result = prices.ohlcv(name, today - timedelta(days=DAYS * 2 + 10), today,
                              cache_dir=prices.default_cache_dir(home), now=now, allow_fetch=True)
        closes = [b["close"] for b in result.bars][-DAYS:]
        # stale bars + error keep the old values with data-error; never a refresh trigger (no loop)
        view = price_view(closes, result.error or (None if len(closes) >= 2 else "unavailable"))
    except Exception as exc:   # never a 500: the card just says "no prices"
        logger.warning("home price fragment for %s failed: %s", name, type(exc).__name__)
        view = price_view([], "unavailable")
    return render(request, "_home_price_fragment.html", symbol=name, v=view)
