"""Server-side daily price bars for the ticker deep-dive (T4.6) and the home sparklines (T4.8).

The browser never talks to a price vendor: the page asks this module, the module asks upstream's
cached OHLCV loader (``dataflows.vendors.yahoo.ohlcv.load_ohlcv``: it shares the analyses' own
``<data_cache_dir>/<SYMBOL>-YFin-data.csv`` cache and is the only place yfinance is imported, see
tests/test_layering.py), and the bars are kept in the fork's own disk cache.

Cache (``<fork home>/price_cache/<SYMBOL>.json``, written atomically)::

    {"symbol": "NVDA", "source": "upstream-yahoo", "fetched_at": "2026-10-26T12:00:00+00:00",
     "start": "2026-04-01", "end": "2026-10-26", "bars": [{"time": "2026-10-23", "open": ..., ...}]}

* A cache entry serves a request when it covers ``[start, end]`` (the range it was fetched for).
* It is permanent when it was fetched after every requested session had closed (the UTC day of
  ``fetched_at`` is later than ``min(end, today)``). Otherwise today's bar may still be forming, so
  the entry is trusted for ``TODAY_TTL`` (1 h) and refetched after that.
* When a refetch fails but an older entry exists, the old bars are served with ``stale=True`` and
  the error category set.

``ohlcv`` never raises: failures come back as an empty ``PriceResult`` with ``error`` set to one of
``ERRORS``. Every tunable is a keyword so tests run fully offline (``fetch=`` or by patching
``fetch_bars``).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

TODAY_TTL = timedelta(hours=1)
MAX_SPAN_DAYS = 365 * 6
ERRORS = ("invalid_symbol", "invalid_range", "no_data", "rate_limited", "network", "unavailable")
_SYMBOL_RE = re.compile(r"^[A-Za-z0-9.^=+-]{1,32}$")

Bar = dict[str, Any]   # {"time": "YYYY-MM-DD", "open", "high", "low", "close", "volume"}
Fetch = Callable[[str, date, date], list[Bar]]


class PriceError(Exception):
    """Raised by a fetch function; ``category`` is one of ``ERRORS``."""

    def __init__(self, category: str) -> None:
        super().__init__(category)
        self.category = category


@dataclass(frozen=True)
class PriceResult:
    symbol: str
    bars: tuple[Bar, ...] = ()
    error: str | None = None          # one of ERRORS, or None
    source: str | None = None         # "upstream-yahoo" (fresh fetch) or "cache"
    cached: bool = False              # served from the fork's price cache without a fetch
    stale: bool = False               # cache served although a refetch failed (error says why)
    fetched_at: str | None = None

    @property
    def ok(self) -> bool:
        return bool(self.bars)


# --- bar hygiene ----------------------------------------------------------------------------------

def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def clean_bars(raw: Any) -> list[Bar]:
    """Keep well-formed bars only: ISO date, finite positive OHLC, sorted, one per day."""
    seen: dict[str, Bar] = {}
    for item in raw if isinstance(raw, (list, tuple)) else ():
        if not isinstance(item, dict):
            continue
        day = str(item.get("time", ""))[:10]
        try:
            date.fromisoformat(day)
        except ValueError:
            continue
        o, h, lo, c = (_finite(item.get(k)) for k in ("open", "high", "low", "close"))
        if None in (o, h, lo, c) or min(o, h, lo, c) <= 0:   # type: ignore[type-var]
            continue
        volume = _finite(item.get("volume"))
        seen[day] = {"time": day, "open": o, "high": max(h, o, c), "low": min(lo, o, c), "close": c,
                     "volume": volume if volume is not None and volume >= 0 else 0.0}
    return [seen[k] for k in sorted(seen)]


# --- vendors --------------------------------------------------------------------------------------

def _classify(exc: BaseException) -> str:
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    if isinstance(exc, PriceError):
        return exc.category
    if name == "nomarketdataerror":
        return "no_data"
    if "ratelimit" in name or "rate limit" in text or "too many requests" in text or "429" in text:
        return "rate_limited"
    if isinstance(exc, ValueError):
        return "invalid_symbol"
    # upstream wraps transport failures as VendorUnavailableError("... request failed: <Type>")
    if isinstance(exc, (ConnectionError, TimeoutError, OSError)) or any(
            k in name or k in text for k in ("connection", "timeout", "timed out", "ssl", "dns", "network")):
        return "network"
    return "unavailable"


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def fetch_bars(symbol: str, start: date, end: date) -> list[Bar]:
    """Default fetch (monkeypatch this in tests): upstream's cached, look-ahead-safe OHLCV loader.

    ``fill_gaps=False`` keeps the bars as the vendor reported them (no carried-forward prices).
    Raises upstream's ``VendorError`` family or ``PriceError``; ``ohlcv`` classifies them.
    """
    from tradingagents.dataflows.vendors.yahoo.ohlcv import load_ohlcv

    frame = load_ohlcv(symbol, end.isoformat(), fill_gaps=False)
    if frame is None or getattr(frame, "empty", True) or "Close" not in frame.columns:
        raise PriceError("no_data")
    rows = []
    for _, row in frame.iterrows():
        stamp = row.get("Date")
        day = stamp.date() if hasattr(stamp, "date") else stamp
        if not start.isoformat() <= str(day)[:10] <= end.isoformat():
            continue
        rows.append({"time": str(day)[:10], "open": _num(row.get("Open")), "high": _num(row.get("High")),
                     "low": _num(row.get("Low")), "close": _num(row.get("Close")),
                     "volume": _num(row.get("Volume", 0))})
    return rows


# --- cache ----------------------------------------------------------------------------------------

def cache_path(cache_dir: str | Path, symbol: str) -> Path:
    """One JSON file per symbol; unusual characters map to ``_`` plus a short hash, so no collisions."""
    safe = re.sub(r"[^A-Za-z0-9.-]", "_", symbol.upper())
    if safe != symbol.upper():
        safe += "-" + hashlib.sha1(symbol.upper().encode()).hexdigest()[:6]
    return Path(cache_dir) / f"{safe}.json"


def _read_cache(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        date.fromisoformat(data["start"])
        date.fromisoformat(data["end"])
        datetime.fromisoformat(data["fetched_at"])
        data["bars"] = clean_bars(data.get("bars"))
        return data
    except (OSError, ValueError, KeyError, TypeError):
        return None


def write_cache(cache_dir: str | Path, symbol: str, bars: list[Bar], start: date, end: date, *,
                fetched_at: datetime | None = None, source: str = "upstream-yahoo") -> None:
    """Atomic write; also the seeding hook for tests. Silently ignores an unwritable directory."""
    path = cache_path(cache_dir, symbol)
    payload = {"symbol": symbol.upper(), "source": source,
               "fetched_at": (fetched_at or datetime.now(UTC)).isoformat(), "start": start.isoformat(),
               "end": end.isoformat(), "bars": clean_bars(bars)}
    tmp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.replace(tmp, path)
    except OSError:
        logger.warning("price cache write failed for %s", symbol)
        if tmp:
            with contextlib.suppress(OSError):
                os.unlink(tmp)


def _fresh(entry: dict[str, Any], start: date, end: date, now: datetime) -> bool:
    if date.fromisoformat(entry["start"]) > start or date.fromisoformat(entry["end"]) < min(end, now.date()):
        return False
    fetched = datetime.fromisoformat(entry["fetched_at"])
    if fetched.tzinfo is None:
        fetched = fetched.replace(tzinfo=UTC)
    if fetched.date() > min(end, now.date()):   # every requested session was closed at fetch time
        return True
    return now - fetched < TODAY_TTL


# --- public API -----------------------------------------------------------------------------------

def ohlcv(symbol: str, start: date | str, end: date | str, *, cache_dir: str | Path,
          now: datetime | None = None, fetch: Fetch | None = None, allow_fetch: bool = True) -> PriceResult:
    """Daily bars for ``symbol`` over ``[start, end]``. Never raises; see the module docstring."""
    symbol = str(symbol or "").strip().upper()
    if not _SYMBOL_RE.match(symbol):
        return PriceResult(symbol, error="invalid_symbol")
    try:
        first, last = date.fromisoformat(str(start)[:10]), date.fromisoformat(str(end)[:10])
    except ValueError:
        return PriceResult(symbol, error="invalid_range")
    if first > last or (last - first).days > MAX_SPAN_DAYS:
        return PriceResult(symbol, error="invalid_range")
    now = now or datetime.now(UTC)
    path = cache_path(cache_dir, symbol)
    entry = _read_cache(path)
    in_range = [b for b in (entry or {}).get("bars", ()) if first.isoformat() <= b["time"] <= last.isoformat()]
    if entry and _fresh(entry, first, last, now):
        return PriceResult(symbol, tuple(in_range), None if in_range else "no_data", "cache", cached=True,
                           fetched_at=entry["fetched_at"])
    if not allow_fetch:
        usable = entry and in_range
        return PriceResult(symbol, tuple(in_range) if usable else (), None if usable else "unavailable",
                           "cache" if usable else None, cached=bool(usable), stale=bool(usable),
                           fetched_at=entry["fetched_at"] if usable else None)
    source = "upstream-yahoo"
    try:
        raw = (fetch or fetch_bars)(symbol, first, last)
        bars = clean_bars(raw)
        if not bars:
            raise PriceError("no_data")
    except Exception as exc:
        category = _classify(exc)
        if entry and in_range:
            return PriceResult(symbol, tuple(in_range), category, "cache", cached=True, stale=True,
                               fetched_at=entry["fetched_at"])
        return PriceResult(symbol, error=category)
    write_cache(cache_dir, symbol, bars, first, last, fetched_at=now, source=source)
    return PriceResult(symbol, tuple(bars), None, source, fetched_at=now.isoformat())


def sparkline_points(symbol: str, n: int = 30, *, cache_dir: str | Path | None = None,
                     now: datetime | None = None, fetch: Fetch | None = None,
                     allow_fetch: bool = True) -> list[float]:
    """The last ``n`` daily closes (oldest first) for a home-page sparkline; ``[]`` on any problem.

    Contract for T4.8: returns plain floats ready for the ``sparkline`` macro / ``sparkpoints``
    filter; never raises; ``cache_dir`` defaults to ``<fork home>/price_cache``. Pass
    ``allow_fetch=False`` to render from the cache only (no network wait while building a page).
    """
    try:
        n = max(2, min(int(n), 400))
        if cache_dir is None:
            from tradingagents.fork.paths import fork_home

            cache_dir = default_cache_dir(fork_home())
        today = (now or datetime.now(UTC)).date()
        result = ohlcv(symbol, today - timedelta(days=n * 2 + 10), today, cache_dir=cache_dir, now=now,
                       fetch=fetch, allow_fetch=allow_fetch)
        return [b["close"] for b in result.bars][-n:]
    except Exception:
        return []


def default_cache_dir(fork_home: str | Path) -> Path:
    return Path(fork_home) / "price_cache"
