"""Forward scoring: horizons, point-in-time prices, hit rules, idempotence, CLI, daily hook (T5.1). Offline."""

from datetime import UTC, date, datetime, timedelta

import pytest
from typer.testing import CliRunner

from tradingagents.fork import daily, scoring, store

pytestmark = pytest.mark.unit

TRADE = date(2026, 10, 5)      # a Monday, an XNYS session
AS_OF = date(2026, 10, 20)     # 1d (Oct 6) and 5d (Oct 12) are past; 20d (Nov 2) is not


def series(start: date, days: int, fn, *, weekends=False) -> dict:
    out = {}
    for i in range(days):
        d = start + timedelta(days=i)
        if weekends or d.weekday() < 5:
            out[d] = fn(i)
    return out


def price_fn_for(table: dict):
    calls = []

    def fn(ticker, start, end):
        calls.append((ticker, start, end))
        if ticker not in table:
            raise KeyError(ticker)
        # Deliberately returns bars past `end` too: scoring must ignore them.
        return dict(table[ticker])

    fn.calls = calls
    return fn


@pytest.fixture
def conn():
    c = store.connect()
    yield c
    c.close()


def decide(conn, ticker="AAA", rating="Buy", trade=TRADE, asset_class="us_equity", shadow=False,
           decided_at=None):
    run = store.start_run(conn, "analysis", "cli")
    # decided the evening before trade_date, so the entry close (first close after) is trade_date's own
    decided_at = decided_at or f"{trade - timedelta(days=1)}T12:00:00"
    return store.add_decision(conn, run_id=run, ticker=ticker, trade_date=trade.isoformat(), rating=rating,
                              asset_class=asset_class, shadow=shadow, decided_at=decided_at)


def rows(conn):
    return conn.execute("SELECT * FROM settlements ORDER BY decision_id, horizon_days").fetchall()


# AAA: +1% per weekday from 100 on Oct 1; SPY: flat 400.
def table():
    start = date(2026, 10, 1)
    return {"AAA": series(start, 60, lambda i: 100.0 * 1.01 ** i), "SPY": series(start, 60, lambda i: 400.0)}


def test_horizon_dates():
    assert scoring.horizon_from_entry(TRADE, 1, "us_equity") == date(2026, 10, 6)
    assert scoring.horizon_from_entry(TRADE, 5, "us_etf") == date(2026, 10, 12)
    assert scoring.horizon_from_entry(date(2026, 10, 9), 1, "us_equity") == date(2026, 10, 12)   # Fri -> Mon
    assert scoring.horizon_from_entry(date(2026, 11, 25), 1, "us_equity") == date(2026, 11, 27)   # Thanksgiving
    assert scoring.horizon_from_entry(date(2026, 10, 9), 1, "crypto") == date(2026, 10, 10)       # calendar days
    assert scoring.horizon_from_entry(date(2026, 10, 9), 1, "non_us_equity") == date(2026, 10, 12)  # weekdays


@pytest.mark.parametrize("rating,excess,expected", [
    ("Buy", 0.001, True), ("Buy", 0.0, False), ("Buy", -0.02, False),
    ("Overweight", 0.02, True), ("overweight", -0.01, False),
    ("Sell", -0.001, True), ("Sell", 0.0, False), ("Underweight", -0.03, True), ("Underweight", 0.03, False),
    ("Hold", 0.0099, True), ("Hold", -0.0099, True), ("Hold", 0.01, False), ("Hold", -0.02, False),
    ("Mystery", 0.5, None), (None, 0.5, None), ("Buy", None, None),
])
def test_hit_rules(rating, excess, expected):
    assert scoring.is_hit(rating, excess) is expected


def test_settles_due_horizons_only_with_correct_numbers(conn):
    did = decide(conn)
    res = scoring.settle(conn, as_of=AS_OF, price_fn=price_fn_for(table()))
    got = {r["horizon_days"]: r for r in rows(conn)}
    assert set(got) == {1, 5}
    assert res.settled == {1: 1, 5: 1}
    assert 20 not in res.settled         # the 20d horizon has not traded yet
    one = got[1]
    assert one["decision_id"] == did
    # Oct 5 is bar index 4, Oct 6 index 5.
    assert one["close_at_decision"] == pytest.approx(100 * 1.01 ** 4)
    assert one["close_at_horizon"] == pytest.approx(100 * 1.01 ** 5)
    assert one["ret"] == pytest.approx(0.01)
    assert one["bench_ticker"] == "SPY" and one["bench_ret"] == pytest.approx(0)
    assert one["excess"] == pytest.approx(0.01) and one["hit"] == 1
    assert got[5]["ret"] == pytest.approx(1.01 ** 7 - 1)   # Oct 12 is bar index 11


def test_horizon_date_itself_is_not_yet_settled(conn):
    decide(conn)
    # horizon day == as_of and the 16:00 NY close has not happened yet (10:00 NY)
    scoring.settle(conn, as_of=date(2026, 10, 6), price_fn=price_fn_for(table()),
                   now=datetime(2026, 10, 6, 14, 0, tzinfo=UTC))
    assert rows(conn) == []
    scoring.settle(conn, as_of=date(2026, 10, 7), price_fn=price_fn_for(table()))
    assert [r["horizon_days"] for r in rows(conn)] == [1]


def test_future_bars_are_ignored(conn):
    decide(conn)
    t = table()
    for d in list(t["AAA"]):
        if d > date(2026, 10, 6):
            t["AAA"][d] = 999.0   # absurd future prices
            t["SPY"][d] = 1.0
    scoring.settle(conn, as_of=date(2026, 10, 7), horizons=(1,), price_fn=price_fn_for(t))
    (r,) = rows(conn)
    assert r["close_at_horizon"] == pytest.approx(100 * 1.01 ** 5)
    assert r["bench_ret"] == pytest.approx(0)


def test_decision_close_falls_back_to_last_close_before_trade_date(conn):
    decide(conn, trade=date(2026, 10, 10))   # Saturday
    scoring.settle(conn, as_of=date(2026, 10, 14), horizons=(1,), price_fn=price_fn_for(table()))
    (r,) = rows(conn)
    assert r["close_at_decision"] == pytest.approx(100 * 1.01 ** 8)   # Fri Oct 9
    assert r["close_at_horizon"] == pytest.approx(100 * 1.01 ** 11)   # Mon Oct 12


def test_idempotent_rerun_inserts_nothing(conn):
    decide(conn)
    scoring.settle(conn, as_of=AS_OF, price_fn=price_fn_for(table()))
    before = rows(conn)
    again = scoring.settle(conn, as_of=AS_OF, price_fn=price_fn_for(table()))
    assert again.total == 0 and len(rows(conn)) == len(before) == 2


def test_shadow_decisions_are_settled_too(conn):
    decide(conn, shadow=True)
    scoring.settle(conn, as_of=AS_OF, price_fn=price_fn_for(table()))
    assert len(rows(conn)) == 2


def test_crypto_uses_calendar_days_and_btc_benchmark(conn):
    start = date(2026, 10, 1)
    t = {"ETH-USD": series(start, 40, lambda i: 100.0 + i, weekends=True),
         "BTC-USD": series(start, 40, lambda i: 1000.0 + 10 * i, weekends=True)}
    # crypto enters on the bar of the decision's UTC date (Fri Oct 9), 1d = Saturday Oct 10
    decide(conn, ticker="ETH-USD", asset_class="crypto", trade=date(2026, 10, 9), decided_at="2026-10-09T12:00:00")
    scoring.settle(conn, as_of=date(2026, 10, 11), horizons=(1,), price_fn=price_fn_for(t))
    (r,) = rows(conn)
    assert r["bench_ticker"] == "BTC-USD"
    assert r["close_at_horizon"] == pytest.approx(109.0)   # Saturday Oct 10 exists for a coin
    assert r["ret"] == pytest.approx(109 / 108 - 1)
    assert r["bench_ret"] == pytest.approx(1090 / 1080 - 1)


def test_non_us_uses_regional_benchmark_via_upstream(conn):
    start = date(2026, 10, 1)
    t = {"7203.T": series(start, 40, lambda i: 100.0 + i), "^N225": series(start, 40, lambda i: 500.0)}
    decide(conn, ticker="7203.T", asset_class="non_us_equity")
    scoring.settle(conn, as_of=AS_OF, horizons=(1,), price_fn=price_fn_for(t))
    (r,) = rows(conn)
    assert r["bench_ticker"] == "^N225"


def test_sell_and_hold_and_unknown_rating(conn):
    decide(conn, rating="Sell")
    decide(conn, rating="Moonshot")
    scoring.settle(conn, as_of=date(2026, 10, 7), horizons=(1,), price_fn=price_fn_for(table()))
    by = {conn.execute("SELECT rating FROM decisions WHERE id=?", (r["decision_id"],)).fetchone()[0]: r["hit"]
          for r in rows(conn)}
    assert by == {"Sell": 0, "Moonshot": None}   # the stock beat the benchmark: a Sell missed


def test_missing_prices_skip_with_reason_and_never_crash(conn):
    decide(conn, ticker="NOPE")
    decide(conn, ticker="THIN")
    decide(conn, ticker="AAA")
    t = table()
    t["THIN"] = {date(2026, 9, 1): 10.0}   # nothing near the dates
    res = scoring.settle(conn, as_of=date(2026, 10, 7), horizons=(1,), price_fn=price_fn_for(t))
    assert res.skipped["price_error"] == 1 and res.skipped["no_exact_price"] == 1
    assert res.settled[1] == 1
    t2 = table()
    del t2["SPY"]
    res = scoring.settle(conn, as_of=date(2026, 10, 7), horizons=(1,), price_fn=price_fn_for(t2))
    assert res.skipped["price_error"] >= 1


def test_no_progress_between_decision_and_horizon_is_no_price(conn):
    decide(conn)
    t = table()
    t["AAA"] = {d: v for d, v in t["AAA"].items() if d <= TRADE}   # data stops at the decision date
    res = scoring.settle(conn, as_of=AS_OF, horizons=(1,), price_fn=price_fn_for(t))
    assert res.skipped["no_exact_price"] == 1 and rows(conn) == []


def test_dry_run_writes_nothing(conn):
    decide(conn)
    res = scoring.settle(conn, as_of=AS_OF, dry_run=True, price_fn=price_fn_for(table()))
    assert res.total == 2 and rows(conn) == []
    assert res.render().startswith("would settle 2")


def test_summary_has_hit_rate_per_horizon(conn):
    decide(conn)
    text = scoring.settle(conn, as_of=AS_OF, price_fn=price_fn_for(table())).render()
    assert text.startswith("settled 2")
    assert "1d:" in text and "5d:" in text and "hit-rate 100%" in text


# --- CLI + daily ---------------------------------------------------------------------------

def test_cli_settle_dry_run_and_bad_args(conn, monkeypatch):
    import typer

    from tradingagents.fork import cli
    app = typer.Typer()
    cli.register(app)
    monkeypatch.setattr(scoring, "yahoo_prices", price_fn_for(table()))
    decide(conn)
    runner = CliRunner()
    out = runner.invoke(app, ["settle", "--as-of", "2026-10-20", "--horizons", "1,5", "--dry-run"])
    assert out.exit_code == 0, out.output
    assert "would settle 2" in out.output and rows(conn) == []
    out = runner.invoke(app, ["settle", "--as-of", "2026-10-20"])
    assert "settled 2" in out.output and len(rows(conn)) == 2
    assert runner.invoke(app, ["settle", "--as-of", "nonsense"]).exit_code == 2
    assert runner.invoke(app, ["settle", "--horizons", "0"]).exit_code == 2


def test_daily_settle_failure_only_degrades(conn, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("prices down")

    monkeypatch.setattr(scoring, "settle", boom)
    assert daily._run_settle(conn) is False
    monkeypatch.setattr(scoring, "settle", lambda c, **k: scoring.Result())
    assert daily._run_settle(conn) is True
    assert daily.run_status([], False, extra_degraded=True) == "degraded"
