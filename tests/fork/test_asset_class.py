"""T2.4: asset-class detection, analysts per class and the crypto benchmark. No network."""

import logging

import pytest

from tradingagents.fork import asset_class
from tradingagents.memory.settlement import resolve_benchmark

ETF = {"quoteType": "ETF", "exchange": "PCX"}
US_EQ = {"quoteType": "EQUITY", "exchange": "NMS"}


@pytest.fixture(autouse=True)
def _fresh_cache():
    asset_class.clear_cache()
    yield
    asset_class.clear_cache()


@pytest.mark.parametrize("symbol, info, expected", [
    ("SPY", ETF, "us_etf"),
    ("QQQ", {"quoteType": "ETF", "exchange": "NMS"}, "us_etf"),
    ("AAPL", US_EQ, "us_equity"),
    ("BRK-B", {"quoteType": "EQUITY", "exchange": "NYQ"}, "us_equity"),
    ("BTC-USD", None, "crypto"),
    ("ETH-USD", None, "crypto"),
    ("btcusd", None, "crypto"),               # normalised like the data path
    ("SOL-USDT", None, "crypto"),
    ("BTC-EUR", None, "crypto"),
    ("VOD.L", None, "non_us_equity"),
    ("SAP.DE", None, "non_us_equity"),
    ("7203.T", None, "non_us_equity"),
    ("0700.HK", None, "non_us_equity"),
    ("RY.TO", None, "non_us_equity"),
    ("BHP.AX", None, "non_us_equity"),
    ("AIR.PA", None, "non_us_equity"),
    ("ASML.AS", None, "non_us_equity"),
    ("ENI.MI", None, "non_us_equity"),
    ("XYZ", {"quoteType": "CRYPTOCURRENCY"}, "crypto"),
    ("NESN", {"quoteType": "EQUITY", "exchange": "EBS"}, "non_us_equity"),
    ("XYZ", {}, "us_equity"),                 # nothing known: the US-equity default
])
def test_classify_table(symbol, info, expected):
    assert asset_class.classify(symbol, info=info) == expected


def test_class_share_dash_is_not_a_currency_pair(monkeypatch):
    monkeypatch.setattr(asset_class, "_lookup_info", lambda s: None)  # offline: no identity
    assert asset_class.classify("BRK-B") == "unknown"  # never "crypto" (T2.8: no silent equity default)


def test_suffix_wins_over_info():
    assert asset_class.classify("VOD.L", info=US_EQ) == "non_us_equity"


def test_lookup_result_is_cached_per_process(monkeypatch):
    calls = []
    monkeypatch.setattr(asset_class, "_lookup_info", lambda s: calls.append(s) or ETF)

    assert asset_class.classify("SPY") == "us_etf"
    assert asset_class.classify("spy") == "us_etf"
    assert calls == ["SPY"]


def test_failed_lookup_is_unknown_and_is_not_cached(monkeypatch):
    answers = iter([None, ETF])
    monkeypatch.setattr(asset_class, "_lookup_info", lambda s: next(answers))

    assert asset_class.classify("SPY") == "unknown"
    assert asset_class.classify("SPY") == "us_etf"


def test_suffix_hits_make_no_lookup(monkeypatch):
    def boom(symbol):
        raise AssertionError("no lookup expected")
    monkeypatch.setattr(asset_class, "_lookup_info", boom)

    assert asset_class.classify("BTC-USD") == "crypto"
    assert asset_class.classify("VOD.L") == "non_us_equity"


FORK = {"fork": {"roles": {}}}


def test_crypto_drops_fundamentals_with_a_logged_note(caplog):
    with caplog.at_level(logging.INFO, logger="tradingagents.fork.asset_class"):
        got = asset_class.analysts_for("BTC-USD", ("market", "social", "news", "fundamentals"), FORK, environ={})

    assert got == ("market", "social", "news")
    assert "fundamentals" in caplog.text and "crypto" in caplog.text


def test_other_classes_keep_what_was_requested():
    four = ("market", "social", "news", "fundamentals")
    assert asset_class.analysts_for("VOD.L", four, FORK, environ={}) == four
    assert asset_class.analysts_for("VOD.L", ("market",), FORK, environ={}) == ("market",)


def test_crypto_with_only_fundamentals_requested_gets_the_class_set():
    assert asset_class.analysts_for("ETH-USD", ("fundamentals",), FORK, environ={}) == ("market", "social", "news")


def test_config_override_by_class_accepts_the_user_facing_name():
    config = {"fork": {"analysts_by_asset_class": {"crypto": ["market", "sentiment"], "non_us_equity": ["market", "news"]}}}
    four = ("market", "social", "news", "fundamentals")

    assert asset_class.analysts_for("BTC-USD", four, config, environ={}) == ("market", "social")
    assert asset_class.analysts_for("SAP.DE", four, config, environ={}) == ("market", "news")
    assert asset_class.analysts_for("SAP.DE", ("fundamentals",), config, environ={}) == ("market", "news")


def test_unknown_class_or_analyst_in_the_override_is_rejected():
    with pytest.raises(ValueError, match="asset class"):
        asset_class.analysts_for("BTC-USD", ("market",), {"fork": {"analysts_by_asset_class": {"bonds": ["market"]}}}, environ={})
    with pytest.raises(ValueError, match="analyst"):
        asset_class.analysts_for("BTC-USD", ("market",), {"fork": {"analysts_by_asset_class": {"crypto": ["tarot"]}}}, environ={})


def test_fork_off_changes_nothing():
    four = ("market", "social", "news", "fundamentals")
    assert asset_class.analysts_for("BTC-USD", four, {}, environ={}) == four
    config = {"benchmark_map": {"": "SPY"}}
    assert asset_class.with_crypto_benchmark(config, environ={}) is config


def test_env_flag_turns_the_fork_on():
    got = asset_class.analysts_for("BTC-USD", ("market", "fundamentals"), {}, environ={"TRADINGAGENTS_FORK": "1"})
    assert got == ("market",)


def test_crypto_benchmark_is_btc_usd_and_the_caller_config_is_untouched():
    config = {"fork": {"roles": {}}, "benchmark_ticker": None,
              "benchmark_map": {".T": "^N225", "": "SPY"}}
    out = asset_class.with_crypto_benchmark(config, environ={})

    for coin in ("BTC-USD", "ETH-USD", "SOL-USDT", "BTCUSD"):
        assert resolve_benchmark(coin, out) == "BTC-USD"
    assert resolve_benchmark("BTC-USD", out) == "BTC-USD"   # alpha of BTC vs itself is 0 by design
    assert resolve_benchmark("7203.T", out) == "^N225"
    assert resolve_benchmark("AAPL", out) == "SPY"
    assert resolve_benchmark("ETH-USD", config) == "SPY"    # the original is unchanged


def test_an_explicit_benchmark_ticker_still_wins():
    config = {"fork": {"roles": {}}, "benchmark_ticker": "ETH-USD", "benchmark_map": {"": "SPY"}}
    out = asset_class.with_crypto_benchmark(config, environ={})
    assert resolve_benchmark("BTC-USD", out) == "ETH-USD"
