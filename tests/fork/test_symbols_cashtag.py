"""Cashtag and ApeWisdom id mapping (T2.2)."""

import pytest

from tradingagents.fork.sentiment.symbols import apewisdom_id, cashtag


@pytest.mark.parametrize(
    ("symbol", "expected"),
    [
        ("AAPL", "$AAPL"),
        ("aapl", "$AAPL"),
        ("BTC-USD", "$BTC"),
        ("ETH-USD", "$ETH"),
        ("DOGE-USD", "$DOGE"),
        ("SPY", "$SPY"),
        ("BRK-B", "$BRK.B"),
        ("VOD.L", None),
        ("^GSPC", None),
        ("EURUSD=X", None),
        ("", None),
    ],
)
def test_cashtag_table(symbol, expected):
    assert cashtag(symbol) == expected


def test_cashtag_override_wins_and_maps_unknown():
    assert cashtag("VOD.L", {"VOD.L": "$VOD"}) == "$VOD"
    assert cashtag("AAPL", {"AAPL": "$AAPL.US"}) == "$AAPL.US"


@pytest.mark.parametrize(
    ("symbol", "expected"),
    [
        ("AAPL", "AAPL"),
        ("BRK-B", "BRK.B"),
        ("BTC-USD", "BTC.X"),
        ("ETH-USD", "ETH.X"),
        ("VOD.L", None),
        ("^GSPC", None),
    ],
)
def test_apewisdom_id_table(symbol, expected):
    assert apewisdom_id(symbol) == expected


def test_apewisdom_id_override():
    assert apewisdom_id("VOD.L", {"VOD.L": "VOD"}) == "VOD"
