"""Forward scoring (T5.1, SPEC flow 6): settle each decision against what the market did next.

Honest timing (T5.6): a decision's entry is the FIRST daily close strictly after its ``decided_at``
(``trade_date`` is only the data date the analysis used). US: the XNYS session close; crypto: the
bar of the decided_at UTC date (Yahoo stamps bar D at its UTC open; it is final at D+1 00:00Z);
non-US: the first weekday after the decided_at UTC date.
Horizons h in {1,5,20} count from the entry session (XNYS sessions / calendar days / weekdays). A
horizon is due once its bar is final (date < as_of, or equal and past ``_close_complete``). US and
crypto need the exact entry/horizon closes and exact benchmark dates, else ``no_exact_price``; only
the non-US weekday fallback tolerates gaps of up to 5 days: the entry close is the first close on
or after the entry date (never an earlier one), the horizon close the last on or before the
horizon date. ``as_of`` may not be later than today in New York. The Hold band is base x sqrt(h):
1% equities/ETFs, 3% crypto (see ``HOLD_BASE``).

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
import math
import sqlite3
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from tradingagents.fork import store

logger = logging.getLogger(__name__)

NY = ZoneInfo("America/New_York")
HORIZONS = (1, 5, 20)
US_CLASSES = ("us_equity", "us_etf")
EXACT_CLASSES = (*US_CLASSES, "crypto")   # exact-date prices; everything else may be a few days stale
# Hold hit band = base x sqrt(horizon): a flat call must stay inside the move a random walk makes
# over that horizon. base 1% for equities/ETFs (every non-crypto class), 3% for crypto (including
# crypto scored against CASH). h=1/5/20 -> equities 1.00%/2.24%/4.47%, crypto 3.00%/6.71%/13.42%.
# Buy/Overweight (excess > 0) and Sell/Underweight (excess < 0) do not depend on either.
HOLD_BASE = 0.01
HOLD_BASE_CRYPTO = 0.03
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


def _parse_utc(text: str) -> datetime:
    moment = datetime.fromisoformat(str(text).strip().replace("Z", "+00:00"))
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


def _xnys():
    import exchange_calendars as xcals

    return xcals.get_calendar("XNYS")


def entry_date(decided_at: datetime, asset_class: str) -> date:
    """Date of the first daily close strictly after ``decided_at`` (aware datetime).

    US equities/ETFs: the XNYS session close (16:00 America/New_York, early closes honoured).
    Crypto: Yahoo stamps bar D at its UTC open and the bar is final at D+1 00:00Z, so the first
    close after the decision is the bar of the decision's UTC date (a decision at exactly D 00:00Z
    also enters on bar D: it opens then and closes after the decision). Everything else: the first
    weekday whose date is after the UTC date of the decision (the local close time is unknown, so
    this never reuses a close that may already have happened). The decision's ``trade_date`` is
    only the data date the analysis used; it plays no part here.
    """
    decided = decided_at.astimezone(UTC)
    if asset_class == "crypto":
        return decided.date()
    if asset_class in US_CLASSES:
        try:
            import pandas as pd

            cal = _xnys()
            session = cal.date_to_session(pd.Timestamp(decided.astimezone(NY).date() - timedelta(days=1)),
                                          direction="next")
            while cal.session_close(session).to_pydatetime() <= decided:
                session = cal.next_session(session)
            return session.date()
        except Exception:   # noqa: BLE001 - calendar bounds / import trouble: weekdays at 16:00 NY
            logger.warning("exchange calendar unavailable, using weekdays")
            day = decided.astimezone(NY).date()
            while day.weekday() >= 5 or datetime.combine(day, time(16), NY) <= decided:
                day += timedelta(days=1)
            return day
    day = decided.date() + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


def horizon_from_entry(entry: date, horizon: int, asset_class: str) -> date:
    """The date h sessions after the entry session (crypto: h calendar days; non-US: h weekdays)."""
    if asset_class == "crypto":
        return entry + timedelta(days=horizon)
    if asset_class in US_CLASSES:
        try:
            import pandas as pd

            return _xnys().session_offset(pd.Timestamp(entry), horizon).date()
        except Exception:   # noqa: BLE001
            logger.warning("exchange calendar unavailable, using weekdays")
    return _weekday_offset(entry, horizon)


def _close_complete(day: date, asset_class: str) -> datetime:
    """The moment the bar dated ``day`` is final: the session close (US), the end of the UTC day
    (crypto: the bar labelled D runs through D 24:00Z), end of the calendar day (non-US)."""
    if asset_class in US_CLASSES:
        try:
            import pandas as pd

            return _xnys().session_close(pd.Timestamp(day)).to_pydatetime()
        except Exception:   # noqa: BLE001
            return datetime.combine(day, time(16), NY).astimezone(UTC)
    return datetime.combine(day + timedelta(days=1), time(0), UTC)


def hold_band(horizon: int = 1, asset_class: str | None = None) -> float:
    """Half-width of the Hold hit band: ``HOLD_BASE`` (1% equities/ETFs, 3% crypto) x sqrt(h)."""
    base = HOLD_BASE_CRYPTO if asset_class == "crypto" else HOLD_BASE
    return base * math.sqrt(horizon)


def is_hit(rating: str | None, excess: float | None, horizon: int = 1,
           asset_class: str | None = None) -> bool | None:
    if excess is None:
        return None
    key = (rating or "").strip().lower()
    if key in BUY:
        return excess > 0
    if key in SELL:
        return excess < 0
    if key == "hold":
        return abs(excess) < hold_band(horizon, asset_class)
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


def _close_on_or_after(series: Mapping[date, float], target: date) -> tuple[date, float] | None:
    """The first close dated >= target and at most MAX_STALE_DAYS later; earlier bars are never used."""
    days = [d for d, v in series.items() if d >= target and v and v > 0]
    if not days:
        return None
    day = min(days)
    if (day - target).days > MAX_STALE_DAYS:
        return None
    return day, float(series[day])


def _close_on(series: Mapping[date, float], target: date) -> tuple[date, float] | None:
    """The close dated exactly ``target``, else None (no staleness allowed)."""
    value = series.get(target)
    return (target, float(value)) if value and value > 0 else None


# --- the pass --------------------------------------------------------------------------------

class FutureAsOfError(ValueError):
    """``as_of`` is later than today in America/New_York."""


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
           classify_fn: Callable[[str], str] | None = None, now: datetime | None = None) -> Result:
    """Settle every decision (shadow too) whose horizon close has happened as of ``as_of``.

    ``as_of`` defaults to today in New York and may not be later than it (FutureAsOfError).
    ``now`` (aware, default the wall clock) decides whether a horizon falling on ``as_of`` itself
    has closed yet.
    """
    if config is None:
        from tradingagents.default_config import DEFAULT_CONFIG
        config = DEFAULT_CONFIG
    now = (now or datetime.now(UTC)).astimezone(UTC)
    today = now.astimezone(NY).date()
    as_of_day = date.fromisoformat(str(as_of)) if as_of else today
    if as_of_day > today:
        raise FutureAsOfError(f"as_of {as_of_day} is later than today in New York ({today})")
    price_fn = price_fn or yahoo_prices
    result = Result(dry_run=dry_run)

    # 1. due items: (decision, horizon, asset class, entry date, horizon date, benchmark)
    items = []
    for h in horizons:
        for d in store.unsettled_decisions(conn, h, as_of=as_of_day, include_shadow=True):
            try:
                date.fromisoformat(d.trade_date)     # the analysis data date: kept, never scored from
                decided = _parse_utc(d.decided_at)
            except ValueError:
                result.skipped["bad_date"] += 1
                continue
            klass = _asset_class(d, classify_fn)
            entry = entry_date(decided, klass)
            hdate = horizon_from_entry(entry, h, klass)
            closed = hdate < as_of_day or (hdate == as_of_day and now >= _close_complete(hdate, klass))
            if not closed:
                result.skipped["not_due"] += 1
                continue
            bench = _benchmark(d.ticker, klass, config)
            if _norm(bench) == _norm(d.ticker):
                bench = CASH
            items.append((d, h, entry, klass, hdate, bench))

    # 2. one price fetch per ticker over the widest window needed
    spans: dict[str, list[date]] = {}
    for d, _h, entry, _k, hdate, bench in items:
        for t in (d.ticker, bench):
            if t == CASH:
                continue
            lo, hi = spans.setdefault(t, [entry, hdate])
            spans[t] = [min(lo, entry), max(hi, hdate)]
    prices: dict[str, Mapping[date, float] | None] = {}
    for t, (lo, hi) in spans.items():
        try:
            prices[t] = price_fn(t, lo - timedelta(days=LOOKBACK_DAYS), hi)
        except Exception:   # noqa: BLE001 - a failed fetch skips its items, never the pass
            logger.warning("settle: prices for %s unavailable", t)
            prices[t] = None

    # 3. score
    for d, h, entry, klass, hdate, bench in items:
        own = prices.get(d.ticker)
        ref = None if bench == CASH else prices.get(bench)
        if own is None or (bench != CASH and ref is None):
            result.skipped["price_error"] += 1
            continue
        exact = klass in EXACT_CLASSES
        if exact:    # US / crypto: the very entry and horizon closes, no staleness
            c0, c1 = _close_on(own, entry), _close_on(own, hdate)
        else:        # non-US weekday fallback: entry searched forward (never a pre-entry bar), horizon back
            c0, c1 = _close_on_or_after(own, entry), _close_on_or_before(own, hdate)
        if c0 is None or c1 is None or c1[0] <= c0[0]:
            result.skipped["no_exact_price" if exact else "no_price"] += 1
            continue
        if bench == CASH:
            bench_ret = 0.0
        else:
            if exact:
                b0, b1 = _close_on(ref, c0[0]), _close_on(ref, c1[0])
            else:
                # benchmark entry searched forward like the own entry (never a pre-entry bar);
                # the horizon close stays on-or-before
                b0, b1 = _close_on_or_after(ref, entry), _close_on_or_before(ref, c1[0])
            if b0 is None or b1 is None or b1[0] <= b0[0]:
                result.skipped["no_exact_price" if exact else "no_bench_price"] += 1
                continue
            bench_ret = b1[1] / b0[1] - 1
        ret = c1[1] / c0[1] - 1
        excess = ret - bench_ret
        hit = is_hit(d.rating, excess, h, klass)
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
