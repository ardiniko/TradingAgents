"""Forward scoring (T5.1, SPEC flow 6): settle each decision against what the market did next.

For a decision on ``trade_date`` and a horizon of h trading days, once the horizon date has
passed (strictly before ``as_of``) we record the return from the decision close to the horizon
close, the benchmark's return over the same dates, the excess, and whether the call was right.

Calendars: XNYS sessions for US equities/ETFs; calendar days for crypto; every other market
(regional, ``non_us_equity``) falls back to plain weekdays (no regional holiday calendar), so a
local holiday can shift the horizon by a day. Benchmarks: SPY (US), the regional index through
upstream ``resolve_benchmark`` (non-US), BTC-USD (crypto).

Only prices dated on or before the horizon date are ever used (later bars in a price series are
dropped), the table is append-only and idempotent (UNIQUE decision/horizon), and a missing price
skips the item with a counted reason, never a crash.

Self-benchmark (T5.5): when the resolved benchmark is the decision's own symbol (BTC-USD vs the
crypto benchmark, SPY vs SPY), excess would always be 0 and no directional call could ever hit, so
it is scored against cash instead: bench_ticker "CASH", bench_ret 0.0, excess = ret.

Hit rules (``is_hit``): Buy/Overweight -> excess > 0; Sell/Underweight -> excess < 0;
Hold -> |excess| < 1%; any other rating -> NULL.
"""

from __future__ import annotations

import logging
import sqlite3
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from tradingagents.fork import store

logger = logging.getLogger(__name__)

NY = ZoneInfo("America/New_York")
HORIZONS = (1, 5, 20)
HOLD_BAND = 0.01
MAX_STALE_DAYS = 5          # a close older than this, relative to its target date, is "no price"
LOOKBACK_DAYS = 10          # fetch window before the earliest trade date, to find a close <= it
CASH = "CASH"              # bench_ticker recorded when a symbol is its own benchmark
BUY, SELL =("buy", "overweight"), ("sell", "underweight")

# (ticker, start, end) inclusive -> {bar date: close}
PriceFn = Callable[[str, date, date], Mapping[date, float]]


# --- prices ----------------------------------------------------------------------------------

def yahoo_prices(ticker: str, start: date, end: date) -> dict[date, float]:
    """Daily closes in [start, end] through the upstream Yahoo helpers (get_closes, _by_day)."""
    from tradingagents.dataflows.vendors.yahoo.market import get_closes
    from tradingagents.memory.settlement import _by_day

    closes = _by_day(get_closes(ticker, start.isoformat(), (end + timedelta(days=1)).isoformat()))
    return {ts.date(): float(v) for ts, v in closes.items() if start <= ts.date() <= end}


# --- calendar --------------------------------------------------------------------------------

def _weekday_offset(base: date, n: int) -> date:
    d = base
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    left = n
    while left > 0:
        d += timedelta(days=1)
        if d.weekday() < 5:
            left -= 1
    return d


def horizon_date(trade_date: date, horizon: int, asset_class: str) -> date:
    """The date h trading days after ``trade_date`` (crypto: h calendar days)."""
    if asset_class == "crypto":
        return trade_date + timedelta(days=horizon)
    if asset_class in ("us_equity", "us_etf"):
        try:
            import exchange_calendars as xcals
            import pandas as pd

            cal = xcals.get_calendar("XNYS")
            base = cal.date_to_session(pd.Timestamp(trade_date), direction="previous")
            return cal.session_offset(base, horizon).date()
        except Exception:   # noqa: BLE001 - calendar bounds / import trouble: weekdays
            logger.warning("exchange calendar unavailable, using weekdays")
    return _weekday_offset(trade_date, horizon)


def is_hit(rating: str | None, excess: float | None) -> bool | None:
    if excess is None:
        return None
    key = (rating or "").strip().lower()
    if key in BUY:
        return excess > 0
    if key in SELL:
        return excess < 0
    if key == "hold":
        return abs(excess) < HOLD_BAND
    return None


def _close_on_or_before(series: Mapping[date, float], target: date) -> tuple[date, float] | None:
    """The last close dated <= target and at most MAX_STALE_DAYS older; later bars are ignored."""
    days = [d for d, v in series.items() if d <= target and v and v > 0]
    if not days:
        return None
    day = max(days)
    if (target - day).days > MAX_STALE_DAYS:
        return None
    return day, float(series[day])


# --- the pass --------------------------------------------------------------------------------

@dataclass
class Result:
    settled: Counter = field(default_factory=Counter)        # horizon -> count
    hits: Counter = field(default_factory=Counter)           # horizon -> hits
    judged: Counter = field(default_factory=Counter)         # horizon -> settled with hit not NULL
    skipped: Counter = field(default_factory=Counter)        # reason -> count
    dry_run: bool = False

    @property
    def total(self) -> int:
        return sum(self.settled.values())

    def hit_rate(self, horizon: int) -> float | None:
        n = self.judged[horizon]
        return self.hits[horizon] / n if n else None

    def render(self) -> str:
        verb = "would settle" if self.dry_run else "settled"
        lines = [f"{verb} {self.total}"]
        if self.skipped:
            lines.append("skipped: " + ", ".join(f"{k} {v}" for k, v in sorted(self.skipped.items())))
        else:
            lines.append("skipped: none")
        for h in sorted(self.settled):
            rate = self.hit_rate(h)
            shown = "n/a" if rate is None else f"{rate:.0%} ({self.hits[h]}/{self.judged[h]})"
            lines.append(f"  {h}d: {self.settled[h]} {verb.split()[-1]}, hit-rate {shown}")
        return "\n".join(lines)


def _asset_class(decision, classify_fn: Callable[[str], str] | None) -> str:
    from tradingagents.fork import asset_class as ac

    if decision.asset_class in ac.ASSET_CLASSES:
        return decision.asset_class
    try:
        found = (classify_fn or ac.classify)(decision.ticker)
    except Exception:   # noqa: BLE001 - classification never blocks scoring
        found = ac.UNKNOWN
    return found if found in ac.ASSET_CLASSES else ac.US_EQUITY


def _norm(ticker: str) -> str:
    return (ticker or "").strip().upper()


def _benchmark(ticker: str, asset_class: str, config: Mapping) -> str:
    from tradingagents.fork.asset_class import CRYPTO, CRYPTO_BENCHMARK
    from tradingagents.memory.settlement import resolve_benchmark

    return CRYPTO_BENCHMARK if asset_class == CRYPTO else resolve_benchmark(ticker, dict(config))


def settle(conn: sqlite3.Connection, *, as_of: date | str | None = None, horizons=HORIZONS,
           price_fn: PriceFn | None = None, dry_run: bool = False, config: Mapping | None = None,
           classify_fn: Callable[[str], str] | None = None) -> Result:
    """Settle every decision (shadow too) whose horizon date is before ``as_of``."""
    if config is None:
        from tradingagents.default_config import DEFAULT_CONFIG
        config = DEFAULT_CONFIG
    as_of_day = (date.fromisoformat(str(as_of)) if as_of else datetime.now(NY).date())
    price_fn = price_fn or yahoo_prices
    result = Result(dry_run=dry_run)

    # 1. due items: (decision, horizon, asset class, horizon date, benchmark)
    items = []
    for h in horizons:
        for d in store.unsettled_decisions(conn, h, as_of=as_of_day, include_shadow=True):
            try:
                trade_day = date.fromisoformat(d.trade_date)
            except ValueError:
                result.skipped["bad_trade_date"] += 1
                continue
            klass = _asset_class(d, classify_fn)
            hdate = horizon_date(trade_day, h, klass)
            if hdate >= as_of_day:
                result.skipped["not_due"] += 1
                continue
            bench = _benchmark(d.ticker, klass, config)
            if _norm(bench) == _norm(d.ticker):
                bench = CASH
            items.append((d, h, trade_day, klass, hdate, bench))

    # 2. one price fetch per ticker over the widest window needed
    spans: dict[str, list[date]] = {}
    for d, _h, trade_day, _k, hdate, bench in items:
        for t in (d.ticker, bench):
            if t == CASH:
                continue
            lo, hi = spans.setdefault(t, [trade_day, hdate])
            spans[t] = [min(lo, trade_day), max(hi, hdate)]
    prices: dict[str, Mapping[date, float] | None] = {}
    for t, (lo, hi) in spans.items():
        try:
            prices[t] = price_fn(t, lo - timedelta(days=LOOKBACK_DAYS), hi)
        except Exception:   # noqa: BLE001 - a failed fetch skips its items, never the pass
            logger.warning("settle: prices for %s unavailable", t)
            prices[t] = None

    # 3. score
    for d, h, trade_day, _klass, hdate, bench in items:
        own = prices.get(d.ticker)
        ref = None if bench == CASH else prices.get(bench)
        if own is None or (bench != CASH and ref is None):
            result.skipped["price_error"] += 1
            continue
        c0, c1 = _close_on_or_before(own, trade_day), _close_on_or_before(own, hdate)
        if c0 is None or c1 is None or c1[0] <= c0[0]:
            result.skipped["no_price"] += 1
            continue
        if bench == CASH:
            bench_ret = 0.0
        else:
            b0, b1 = _close_on_or_before(ref, c0[0]), _close_on_or_before(ref, c1[0])
            if b0 is None or b1 is None or b1[0] <= b0[0]:
                result.skipped["no_bench_price"] += 1
                continue
            bench_ret = b1[1] / b0[1] - 1
        ret = c1[1] / c0[1] - 1
        excess = ret - bench_ret
        hit = is_hit(d.rating, excess)
        if not dry_run:
            try:
                store.add_settlement(conn, decision_id=d.id, horizon_days=h, close_at_decision=c0[1],
                                     close_at_horizon=c1[1], ret=ret, bench_ticker=bench,
                                     bench_ret=bench_ret, excess=excess, hit=hit)
            except sqlite3.IntegrityError:
                result.skipped["already_settled"] += 1
                continue
        result.settled[h] += 1
        if hit is not None:
            result.judged[h] += 1
            result.hits[h] += int(hit)
    return result
