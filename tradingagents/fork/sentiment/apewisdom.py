"""ApeWisdom client: Reddit/WSB mention rankings, keyless and live-only.

``GET https://apewisdom.io/api/v1.0/filter/{all-stocks|all-crypto}/page/{n}`` returns
``{"count", "pages", "current_page", "results": [{"rank", "ticker", "name",
"mentions", "upvotes", "rank_24h_ago", "mentions_24h_ago"}]}``, 100 rows a page.
Crypto tickers carry a ``.X`` suffix (``BTC.X``) and the 24h fields can be null.

Failures never raise and never keep response bodies or exception text: the result
carries a fixed reason category only (MISTAKES #19). The data has no history, so a
run dated before today gets ``withheld`` (MISTAKES #8).
"""

from __future__ import annotations

import http.client
import json
import threading
from collections.abc import Mapping
from datetime import date
from typing import Literal
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from pydantic import BaseModel

from tradingagents.dataflows.date_window import is_historical
from tradingagents.fork.sentiment.symbols import apewisdom_id, crypto_symbol

Status = Literal["ok", "withheld", "unavailable"]

_URL = "https://apewisdom.io/api/v1.0/filter/{flt}/page/{page}"
_UA = "tradingagents-fork/0.1 (personal research tool)"
TIMEOUT_S = 10
_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_PAGES = 5


class ApeEntry(BaseModel):
    rank: int
    ticker: str
    name: str = ""
    mentions: int = 0
    upvotes: int = 0
    rank_24h_ago: int | None = None
    mentions_24h_ago: int | None = None


class ApeResult(BaseModel):
    status: Status
    entry: ApeEntry | None = None
    reason: str | None = None  # fixed category: timeout|network_error|http_error|parse_error|...


class ApeFailure(Exception):
    """A page fetch failed; ``reason`` is a fixed category (never response text)."""

    def __init__(self, reason: str):
        self.reason = reason


_Failure = ApeFailure  # old private name


_cache: dict[tuple[str, int, str], tuple[list[ApeEntry], int]] = {}
_lock = threading.Lock()


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def _get_json(url: str) -> dict:
    last: _Failure | None = None
    for _ in range(2):  # first try + one retry
        try:
            req = Request(url, headers={"User-Agent": _UA, "Accept": "application/json"})
            with urlopen(req, timeout=TIMEOUT_S) as resp:
                raw = resp.read(_MAX_BYTES + 1)
        except TimeoutError:
            last = _Failure("timeout")
            continue
        except HTTPError:
            last = _Failure("http_error")
            continue
        except (URLError, OSError, http.client.HTTPException):
            last = _Failure("network_error")
            continue
        if len(raw) > _MAX_BYTES:
            raise _Failure("parse_error")
        try:
            data = json.loads(raw)
        except ValueError:
            raise _Failure("parse_error") from None
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise _Failure("parse_error")
        return data
    assert last is not None
    raise last


def _entry(row) -> ApeEntry | None:
    try:
        return ApeEntry.model_validate(row)
    except Exception:
        return None


def fetch_page(flt: str, page: int, day: str) -> tuple[list[ApeEntry], int]:
    """One ranking page as ``(entries, total_pages)``; cached per ``(filter, page, day)``.

    Raises ``ApeFailure`` with a fixed reason category.
    """
    key = (flt, page, day)
    with _lock:
        if key in _cache:
            return _cache[key]
    data = _get_json(_URL.format(flt=flt, page=page))
    entries = [e for e in (_entry(r) for r in data["results"]) if e is not None]
    pages = data.get("pages")
    result = (entries, pages if isinstance(pages, int) and pages > 0 else 1)
    with _lock:
        _cache[key] = result
    return result


_page = fetch_page  # old private name


def lookup(
    symbol: str,
    trade_date: str,
    *,
    max_pages: int = DEFAULT_MAX_PAGES,
    overrides: Mapping[str, str] | None = None,
) -> ApeResult:
    """Find ``symbol`` in the ApeWisdom ranking.

    ``ok`` with ``entry=None`` means the ticker is not ranked in the pages searched.
    """
    if is_historical(trade_date):
        return ApeResult(status="withheld", reason="historical_date")
    ident = apewisdom_id(symbol, overrides)
    if ident is None:
        return ApeResult(status="unavailable", reason="unmapped_symbol")
    flt = "all-crypto" if crypto_symbol(symbol) else "all-stocks"
    day = date.today().isoformat()
    try:
        page = 1
        while page <= max_pages:
            entries, pages = fetch_page(flt, page, day)
            for e in entries:
                if e.ticker.upper() == ident.upper():
                    return ApeResult(status="ok", entry=e)
            if page >= pages:
                break
            page += 1
    except _Failure as f:
        return ApeResult(status="unavailable", reason=f.reason)
    return ApeResult(status="ok")
