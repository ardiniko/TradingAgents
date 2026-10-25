"""Honest settlement timing (T5.6): entry after the decision existed, exact dates, horizon-scaled Hold band."""

import math
from datetime import UTC, date, datetime, timedelta

import pytest

from tradingagents.fork import scoring, store

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)     # far past every date used below
AS_OF = date(2026, 12, 15)


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def series(fn, *, weekends=False, start=date(2026, 10, 1), days=80):
    out = {}
    for i in range(days):
        d = start + timedelta(days=i)
        if weekends or d.weekday() < 5:
            out[d] = fn(d)
    return out


def prices(table):
    def fn(ticker, start, end):
        if ticker not in table:
            raise KeyError(ticker)
        return dict(table[ticker])
    return fn


@pytest.fixture
def conn():
    c = store.connect()
    yield c
    c.close()


def decide(conn, ticker="AAA", rating="Buy", klass="us_equity", trade="2026-10-23",
           decided_at="2026-10-25T08:00:00"):
    run = store.start_run(conn, "analysis", "cli")
    return store.add_decision(conn, run_id=run, ticker=ticker, trade_date=trade, rating=rating,
                              asset_class=klass, decided_at=decided_at)


def rows(conn):
    return conn.execute("SELECT * FROM settlements ORDER BY decision_id, horizon_days").fetchall()


def run_settle(conn, table, **kw):
    kw.setdefault("as_of", AS_OF)
    kw.setdefault("now", NOW)
    kw.setdefault("horizons", (1,))
    return scoring.settle(conn, price_fn=prices(table), **kw)


# --- 1. entry point ----------------------------------------------------------------------------

@pytest.mark.parametrize("decided,klass,entry", [
    ("2026-10-25T08:00:00", "us_equity", date(2026, 10, 26)),    # Sunday -> Monday close
    ("2026-10-26T15:00:00", "us_etf", date(2026, 10, 26)),       # 11:00 NY, before the close
    ("2026-10-26T19:59:59", "us_equity", date(2026, 10, 26)),    # one second before 16:00 NY
    ("2026-10-26T20:00:00", "us_equity", date(2026, 10, 27)),    # exactly at the close: strictly after
    ("2026-10-26T23:00:00", "us_equity", date(2026, 10, 27)),
    ("2026-10-30T21:00:00", "us_equity", date(2026, 11, 2)),     # Friday evening -> Monday
    ("2026-11-25T23:00:00", "us_equity", date(2026, 11, 27)),    # Thanksgiving Thursday is closed
    ("2026-11-02T20:30:00", "us_equity", date(2026, 11, 2)),     # after DST ends the close is 21:00Z
    ("2026-11-02T21:00:00", "us_etf", date(2026, 11, 3)),
    # crypto bar D is stamped at its UTC open and closes at D+1 00:00Z: the entry bar is decided's UTC date
    ("2026-10-25T08:00:00", "crypto", date(2026, 10, 25)),
    ("2026-10-26T00:00:00", "crypto", date(2026, 10, 26)),       # bar opens now, closes after the decision
    ("2026-10-25T23:59:59", "crypto", date(2026, 10, 25)),
    ("2026-10-25T08:00:00", "non_us_equity", date(2026, 10, 26)),   # Sunday -> Monday
    ("2026-10-30T08:00:00", "non_us_equity", date(2026, 11, 2)),    # Friday -> Monday
])
def test_entry_is_first_close_strictly_after_decided_at(decided, klass, entry):
    assert scoring.entry_date(utc(decided), klass) == entry


def test_horizons_count_from_the_entry_session():
    e = date(2026, 10, 26)
    assert scoring.horizon_from_entry(e, 1, "us_equity") == date(2026, 10, 27)
    assert scoring.horizon_from_entry(e, 5, "us_etf") == date(2026, 11, 2)
    assert scoring.horizon_from_entry(e, 20, "us_equity") == date(2026, 11, 23)
    assert scoring.horizon_from_entry(date(2026, 11, 25), 1, "us_equity") == date(2026, 11, 27)
    assert scoring.horizon_from_entry(e, 1, "crypto") == date(2026, 10, 27)
    assert scoring.horizon_from_entry(e, 20, "crypto") == date(2026, 11, 15)
    assert scoring.horizon_from_entry(date(2026, 10, 30), 1, "non_us_equity") == date(2026, 11, 2)
    assert scoring.horizon_from_entry(e, 5, "non_us_equity") == date(2026, 11, 2)


def test_backdated_us_decision_enters_on_the_next_close(conn):
    decide(conn)    # trade_date Fri Oct 23, decided Sun Oct 25 08:00Z
    t = {"AAA": series(lambda d: 100.0 + d.toordinal() - date(2026, 10, 1).toordinal()),
         "SPY": series(lambda d: 400.0)}
    run_settle(conn, t)
    (r,) = rows(conn)
    assert r["close_at_decision"] == pytest.approx(100.0 + 25)    # Mon Oct 26, not Fri Oct 23 (122)
    assert r["close_at_horizon"] == pytest.approx(100.0 + 26)     # Tue Oct 27


def test_backdated_crypto_decision_enters_on_the_bar_closing_2026_10_26_0000z(conn):
    decide(conn, ticker="ETH-USD", klass="crypto")     # decided 2026-10-25T08:00Z
    t = {"ETH-USD": series(lambda d: 100.0 + (d - date(2026, 10, 1)).days, weekends=True),
         "BTC-USD": series(lambda d: 1000.0, weekends=True)}
    run_settle(conn, t)
    (r,) = rows(conn)
    assert r["close_at_decision"] == pytest.approx(124.0)   # bar Oct 25 (closes Oct 26 00:00Z)
    assert r["close_at_horizon"] == pytest.approx(125.0)    # bar Oct 26


def test_a_close_at_or_before_decided_at_is_never_used(conn):
    decide(conn)
    t = {"AAA": {d: v for d, v in series(lambda d: 100.0).items() if d != date(2026, 10, 26)},
         "SPY": series(lambda d: 400.0)}
    res = run_settle(conn, t)
    assert rows(conn) == [] and res.skipped["no_exact_price"] == 1


def test_non_us_entry_searches_forward_for_the_next_available_close(conn):
    decide(conn, ticker="7203.T", klass="non_us_equity")
    own = {d: v for d, v in series(lambda d: 100.0 + d.day).items() if d != date(2026, 10, 26)}  # local holiday
    t = {"7203.T": own, "^N225": series(lambda d: 500.0)}
    run_settle(conn, t, horizons=(5,))
    (r,) = rows(conn)
    assert r["close_at_decision"] == pytest.approx(127.0)    # first close on or after Oct 26 is Tue Oct 27
    assert r["close_at_horizon"] == pytest.approx(102.0)     # 5 weekdays after Oct 26 = Mon Nov 2


# --- 2. strict dates ---------------------------------------------------------------------------

def test_future_as_of_is_rejected(conn):
    decide(conn)
    now = utc("2026-10-25T12:00:00")     # Sunday 08:00 NY
    with pytest.raises(scoring.FutureAsOfError):
        scoring.settle(conn, as_of=date(2026, 10, 26), now=now, price_fn=prices({}))
    # "today" is the New York date: 02:00Z Oct 26 is still Oct 25 in New York
    scoring.settle(conn, as_of=date(2026, 10, 25), now=utc("2026-10-26T02:00:00"), price_fn=prices({}))
    with pytest.raises(scoring.FutureAsOfError):
        scoring.settle(conn, as_of=date(2026, 10, 26), now=utc("2026-10-26T02:00:00"), price_fn=prices({}))


def test_us_horizon_must_be_on_the_exact_date(conn):
    decide(conn)
    t = {"AAA": {d: v for d, v in series(lambda d: 100.0).items() if d != date(2026, 10, 27)},
         "SPY": series(lambda d: 400.0)}
    res = run_settle(conn, t)
    assert rows(conn) == [] and res.skipped["no_exact_price"] == 1


def test_us_benchmark_dates_must_match_exactly(conn):
    decide(conn)
    t = {"AAA": series(lambda d: 100.0),
         "SPY": {d: v for d, v in series(lambda d: 400.0).items() if d != date(2026, 10, 27)}}
    res = run_settle(conn, t)
    assert rows(conn) == [] and res.skipped["no_exact_price"] == 1


def test_crypto_is_exact_too(conn):
    decide(conn, ticker="ETH-USD", klass="crypto")
    t = {"ETH-USD": series(lambda d: 100.0, weekends=True),
         "BTC-USD": {d: v for d, v in series(lambda d: 1.0, weekends=True).items() if d != date(2026, 10, 26)}}
    res = run_settle(conn, t)
    assert rows(conn) == [] and res.skipped["no_exact_price"] == 1


def test_non_us_horizon_may_be_stale_up_to_five_days(conn):
    decide(conn, ticker="7203.T", klass="non_us_equity")
    own = {d: v for d, v in series(lambda d: 100.0).items() if d != date(2026, 11, 2)}   # 5d horizon day
    t = {"7203.T": own, "^N225": series(lambda d: 500.0)}
    run_settle(conn, t, horizons=(5,))
    (r,) = rows(conn)
    assert r["close_at_horizon"] == 100.0
    far = {d: v for d, v in own.items() if d < date(2026, 10, 20) or d > date(2026, 11, 20)}
    decide(conn, ticker="6758.T", klass="non_us_equity")
    res = run_settle(conn, {"6758.T": far, "^N225": series(lambda d: 500.0)}, horizons=(5,))
    assert len(rows(conn)) == 1 and res.skipped["no_price"] == 1


def test_horizon_due_only_after_the_close(conn):
    decide(conn, trade="2026-10-26", decided_at="2026-10-26T08:00:00")    # entry Mon Oct 26, 1d = Tue Oct 27
    t = {"AAA": series(lambda d: 100.0), "SPY": series(lambda d: 400.0)}
    before = run_settle(conn, t, as_of=date(2026, 10, 27), now=utc("2026-10-27T15:00:00"))     # 11:00 NY
    assert rows(conn) == [] and before.skipped["not_due"] == 1
    run_settle(conn, t, as_of=date(2026, 10, 27), now=utc("2026-10-27T20:01:00"))              # 16:01 NY
    assert len(rows(conn)) == 1


def test_crypto_day_bar_is_due_only_once_the_day_is_over(conn):
    decide(conn, ticker="ETH-USD", klass="crypto")     # entry bar Oct 25, 1d bar Oct 26 (final Oct 27 00:00Z)
    t = {"ETH-USD": series(lambda d: 100.0, weekends=True), "BTC-USD": series(lambda d: 1.0, weekends=True)}
    res = run_settle(conn, t, as_of=date(2026, 10, 26), now=utc("2026-10-26T18:00:00"))
    assert rows(conn) == [] and res.skipped["not_due"] == 1
    run_settle(conn, t, as_of=date(2026, 10, 26), now=utc("2026-10-27T00:00:00"))   # NY date still Oct 26
    assert len(rows(conn)) == 1


# --- 3. Hold band ------------------------------------------------------------------------------

@pytest.mark.parametrize("klass,base", [("us_equity", 0.01), ("us_etf", 0.01), ("non_us_equity", 0.01),
                                        ("crypto", 0.03)])
@pytest.mark.parametrize("h", [1, 5, 20])
def test_hold_band_is_base_times_sqrt_h(klass, base, h):
    band = base * math.sqrt(h)
    assert scoring.hold_band(h, klass) == pytest.approx(band)
    inside, outside = band * 0.99, band * 1.01
    assert scoring.is_hit("Hold", inside, h, klass) is True
    assert scoring.is_hit("Hold", -inside, h, klass) is True
    assert scoring.is_hit("Hold", outside, h, klass) is False
    assert scoring.is_hit("Hold", -outside, h, klass) is False


def test_hold_band_table_values():
    assert [round(scoring.hold_band(h, "us_equity"), 4) for h in (1, 5, 20)] == [0.01, 0.0224, 0.0447]
    assert [round(scoring.hold_band(h, "crypto"), 4) for h in (1, 5, 20)] == [0.03, 0.0671, 0.1342]


def test_directional_rules_are_unchanged_by_horizon():
    for h in (1, 5, 20):
        assert scoring.is_hit("Buy", 0.0001, h, "crypto") is True
        assert scoring.is_hit("Overweight", 0.0, h, "us_equity") is False
        assert scoring.is_hit("Sell", -0.0001, h, "us_equity") is True
        assert scoring.is_hit("Underweight", 0.0001, h, "crypto") is False
    assert scoring.is_hit("Hold", 0.01) is False and scoring.is_hit("Hold", 0.0099) is True   # defaults: 1d equity


def test_settle_applies_the_scaled_band_per_asset_class(conn):
    # A Hold with a +5% excess over 5 days: outside the 2.24% equity band, inside the 6.71% crypto band.
    decide(conn, ticker="AAA", rating="Hold")
    decide(conn, ticker="SELF-USD", rating="Hold", klass="crypto")
    # equity: entry Oct 26, 5 sessions later = Nov 2; crypto: entry bar Oct 25, 5 days later = Oct 30
    t = {"AAA": series(lambda d: 105.0 if d >= date(2026, 11, 2) else 100.0), "SPY": series(lambda d: 400.0),
         "SELF-USD": series(lambda d: 105.0 if d >= date(2026, 10, 30) else 100.0, weekends=True),
         "BTC-USD": series(lambda d: 1.0, weekends=True)}
    run_settle(conn, t, horizons=(5,))
    by = {conn.execute("SELECT ticker FROM decisions WHERE id=?", (r["decision_id"],)).fetchone()[0]: r["hit"]
          for r in rows(conn)}
    assert by == {"AAA": 0, "SELF-USD": 1}
