"""Self-benchmark scoring (T5.5): a symbol that is its own benchmark is scored against cash. Offline."""

from datetime import date, timedelta

import pytest

from tradingagents.fork import scoring, store

pytestmark = pytest.mark.unit

TRADE = date(2026, 10, 5)      # a Monday
AS_OF = date(2026, 10, 20)


def series(fn, *, weekends=False, days=60):
    out = {}
    for i in range(days):
        d = date(2026, 10, 1) + timedelta(days=i)
        if weekends or d.weekday() < 5:
            out[d] = fn(i)
    return out


def prices(table):
    def fn(ticker, start, end):
        if ticker.upper() not in table:
            raise KeyError(ticker)
        return dict(table[ticker.upper()])
    return fn


@pytest.fixture
def conn():
    c = store.connect()
    yield c
    c.close()


def decide(conn, ticker, rating, asset_class):
    run = store.start_run(conn, "analysis", "cli")
    return store.add_decision(conn, run_id=run, ticker=ticker, trade_date=TRADE.isoformat(), rating=rating,
                              asset_class=asset_class, decided_at=f"{TRADE - timedelta(days=1)}T12:00:00")


def rows(conn):
    return conn.execute("SELECT * FROM settlements ORDER BY decision_id, horizon_days").fetchall()


def test_btc_underweight_with_falling_price_is_a_hit(conn):
    decide(conn, "BTC-USD", "Underweight", "crypto")
    t = {"BTC-USD": series(lambda i: 1000.0 - 10 * i, weekends=True)}
    scoring.settle(conn, as_of=AS_OF, horizons=(1,), price_fn=prices(t))
    (r,) = rows(conn)
    assert r["bench_ticker"] == "CASH" and r["bench_ret"] == 0.0
    assert r["ret"] < 0 and r["excess"] == pytest.approx(r["ret"])
    assert r["hit"] == 1


def test_btc_buy_with_falling_price_is_a_miss(conn):
    decide(conn, "btc-usd", "Buy", "crypto")
    t = {"BTC-USD": series(lambda i: 1000.0 - 10 * i, weekends=True)}
    scoring.settle(conn, as_of=AS_OF, horizons=(1,), price_fn=prices(t))
    (r,) = rows(conn)
    assert r["bench_ticker"] == "CASH" and r["hit"] == 0


def test_spy_overweight_with_rising_price_is_a_hit(conn):
    decide(conn, "SPY", "Overweight", "us_etf")
    t = {"SPY": series(lambda i: 400.0 * 1.01 ** i)}
    scoring.settle(conn, as_of=AS_OF, horizons=(1,), price_fn=prices(t))
    (r,) = rows(conn)
    assert r["bench_ticker"] == "CASH" and r["bench_ret"] == 0.0
    assert r["excess"] == pytest.approx(0.01) and r["hit"] == 1


def test_self_benchmark_hold_uses_cash_band(conn):
    decide(conn, "SPY", "Hold", "us_etf")
    t = {"SPY": series(lambda i: 400.0 * 1.001 ** i)}
    scoring.settle(conn, as_of=AS_OF, horizons=(1,), price_fn=prices(t))
    (r,) = rows(conn)
    assert r["bench_ticker"] == "CASH" and r["hit"] == 1


def test_non_self_case_unchanged(conn):
    decide(conn, "NVDA", "Buy", "us_equity")
    t = {"NVDA": series(lambda i: 100.0 * 1.01 ** i), "SPY": series(lambda i: 400.0)}
    scoring.settle(conn, as_of=AS_OF, horizons=(1,), price_fn=prices(t))
    (r,) = rows(conn)
    assert r["bench_ticker"] == "SPY" and r["bench_ret"] == pytest.approx(0)
    assert r["excess"] == pytest.approx(0.01) and r["hit"] == 1


def test_self_benchmark_is_idempotent(conn):
    decide(conn, "BTC-USD", "Underweight", "crypto")
    t = {"BTC-USD": series(lambda i: 1000.0 - 10 * i, weekends=True)}
    scoring.settle(conn, as_of=AS_OF, horizons=(1, 5), price_fn=prices(t))
    before = rows(conn)
    again = scoring.settle(conn, as_of=AS_OF, horizons=(1, 5), price_fn=prices(t))
    assert again.total == 0 and len(rows(conn)) == len(before) == 2
