"""T5.9: non-US benchmark entry close is searched forward (never before the entry date)."""

from datetime import UTC, date, datetime, timedelta

import pytest

from tradingagents.fork import scoring, store

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
AS_OF = date(2026, 12, 15)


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
    return scoring.settle(conn, as_of=AS_OF, now=NOW, price_fn=fn, horizons=kw.pop("horizons", (5,)), **kw)


def test_non_us_bench_missing_entry_bar_uses_next_bar_not_an_earlier_one(conn):
    decide(conn, "7203.T", "non_us_equity")             # entry Mon Oct 26, horizon Mon Nov 2
    # pre-entry Fri Oct 23 = 100 (must never be used); Oct 26 missing; Oct 27 = 200; Nov 2 = 220
    bench = {date(2026, 10, 23): 100.0, date(2026, 10, 27): 200.0, date(2026, 11, 2): 220.0}
    own = series(lambda d: 10.0)
    settle(conn, {"7203.T": own, "^N225": bench})
    (r,) = conn.execute("SELECT * FROM settlements").fetchall()
    assert r["bench_ret"] == pytest.approx(0.10)         # 220/200 - 1, not 220/100 - 1


def test_non_us_bench_entry_follows_a_slipped_own_entry_bar(conn):
    decide(conn, "7203.T", "non_us_equity")             # entry Mon Oct 26; own bar missing until Tue Oct 27
    own = {d: v for d, v in series(lambda d: 10.0).items() if d != date(2026, 10, 26)}
    bench = {date(2026, 10, 26): 100.0, date(2026, 10, 27): 200.0, date(2026, 11, 2): 220.0}
    settle(conn, {"7203.T": own, "^N225": bench})
    (r,) = conn.execute("SELECT * FROM settlements").fetchall()
    assert r["bench_ret"] == pytest.approx(0.10)         # same window as the own entry (Oct 27), not Oct 26


def test_non_us_bench_with_only_pre_entry_bars_is_skipped(conn):
    decide(conn, "7203.T", "non_us_equity")
    bench = {date(2026, 10, 22): 100.0, date(2026, 10, 23): 100.0, date(2026, 11, 2): 220.0}
    res = settle(conn, {"7203.T": series(lambda d: 10.0), "^N225": bench})
    assert conn.execute("SELECT * FROM settlements").fetchall() == []
    assert res.skipped["no_bench_price"] == 1


def test_us_exact_date_bench_unchanged(conn):
    decide(conn, "AAPL", "us_equity", decided_at="2026-10-23T12:00:00")
    own = series(lambda d: 10.0)
    full = series(lambda d: 100.0 + d.day)
    res = settle(conn, {"AAPL": own, "SPY": full}, horizons=(1,))
    assert res.settled[1] == 1


def test_us_missing_bench_bar_still_skips(conn):
    decide(conn, "AAPL", "us_equity", decided_at="2026-10-23T12:00:00")
    own = series(lambda d: 10.0)
    gap = {d: v for d, v in series(lambda d: 100.0).items() if d != date(2026, 10, 23)}
    res = settle(conn, {"AAPL": own, "SPY": gap}, horizons=(1,))
    assert res.settled[1] == 0 and res.skipped["no_exact_price"] == 1
