"""T5.8: crypto entry bar is the decision's UTC date; non-US entry close is searched forward."""

from datetime import UTC, date, datetime, timedelta

import pytest

from tradingagents.fork import scoring, store

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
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


@pytest.fixture
def conn():
    c = store.connect()
    yield c
    c.close()


def decide(conn, ticker, klass, decided_at="2026-10-25T08:00:00"):
    run = store.start_run(conn, "analysis", "cli")
    return store.add_decision(conn, run_id=run, ticker=ticker, trade_date="2026-10-23", rating="Buy",
                              asset_class=klass, decided_at=decided_at)


def settle(conn, table, **kw):
    def fn(ticker, start, end):
        return dict(table[ticker])
    kw.setdefault("horizons", (1,))
    return scoring.settle(conn, as_of=kw.pop("as_of", AS_OF), now=kw.pop("now", NOW), price_fn=fn, **kw)


def rows(conn):
    return conn.execute("SELECT * FROM settlements").fetchall()


def test_horizon_date_helper_is_gone():
    assert not hasattr(scoring, "horizon_date")


def test_crypto_entry_bar_is_the_utc_date_of_the_decision():
    e = scoring.entry_date(utc("2026-10-25T08:00:00"), "crypto")
    assert e == date(2026, 10, 25)                       # bar Oct 25 closes Oct 26 00:00Z
    assert scoring._close_complete(e, "crypto") == utc("2026-10-26T00:00:00")
    assert scoring.horizon_from_entry(e, 1, "crypto") == date(2026, 10, 26)
    # non-UTC input is normalised to UTC: 2026-10-25 22:00 -05:00 is Oct 26 03:00Z
    assert scoring.entry_date(datetime.fromisoformat("2026-10-25T22:00:00-05:00"), "crypto") == date(2026, 10, 26)


def test_crypto_decision_at_exactly_0000z_enters_on_that_days_bar():
    e = scoring.entry_date(utc("2026-10-26T00:00:00"), "crypto")
    assert e == date(2026, 10, 26)
    assert scoring._close_complete(e, "crypto") > utc("2026-10-26T00:00:00")   # closes after the decision


def test_crypto_settles_entry_bar_to_one_day_bar(conn):
    decide(conn, "ETH-USD", "crypto")
    t = {"ETH-USD": series(lambda d: float(d.day), weekends=True), "BTC-USD": series(lambda d: 1.0, weekends=True)}
    settle(conn, t)
    (r,) = rows(conn)
    assert (r["close_at_decision"], r["close_at_horizon"]) == (25.0, 26.0)


def test_non_us_missing_entry_bar_uses_next_available_never_an_earlier_one(conn):
    decide(conn, "7203.T", "non_us_equity")             # entry date Mon Oct 26
    own = {d: v for d, v in series(lambda d: float(d.day)).items() if d != date(2026, 10, 26)}
    t = {"7203.T": own, "^N225": series(lambda d: 500.0)}
    settle(conn, t, horizons=(5,))
    (r,) = rows(conn)
    assert r["close_at_decision"] == 27.0               # Oct 27, not Fri Oct 23 (23.0)
    assert r["close_at_horizon"] == 2.0                 # Nov 2


def test_non_us_entry_close_never_precedes_the_entry_date(conn):
    decide(conn, "7203.T", "non_us_equity")
    # only bars before the entry date exist, plus the horizon bar far later than the 5-day window
    own = {date(2026, 10, 22): 22.0, date(2026, 10, 23): 23.0, date(2026, 11, 20): 20.0}
    res = settle(conn, {"7203.T": own, "^N225": series(lambda d: 500.0)}, horizons=(5,))
    assert rows(conn) == [] and res.skipped["no_price"] == 1


def test_forward_lookup_helper_bounds():
    s = {date(2026, 10, 23): 1.0, date(2026, 10, 28): 2.0, date(2026, 11, 30): 3.0}
    assert scoring._close_on_or_after(s, date(2026, 10, 26)) == (date(2026, 10, 28), 2.0)
    assert scoring._close_on_or_after(s, date(2026, 10, 29)) is None     # next bar is > 5 days away
    assert scoring._close_on_or_after(s, date(2026, 10, 23)) == (date(2026, 10, 23), 1.0)
