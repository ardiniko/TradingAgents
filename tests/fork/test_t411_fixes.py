"""T4.11: aligned markdown tables carry no inline style (CSP), the ticker detail page renders from the
price cache only, and symbol validators reject leading punctuation."""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from tradingagents.fork import watchlist
from tradingagents.fork.dashboard import prices
from tradingagents.fork.dashboard.app import create_app
from tradingagents.fork.dashboard.routes import reports, ticker_detail

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)
ALIGNED = "| Left | Mid | Right |\n|:--|:-:|--:|\n| a | b | 1 |\n| c | d | 2 |\n"


def test_aligned_table_has_classes_and_no_style_attribute():
    html = str(reports.render_markdown(ALIGNED))
    assert "style=" not in html
    assert html.count('class="ta-left"') == 3 and html.count('class="ta-center"') == 3
    assert html.count('class="ta-right"') == 3
    assert "<th class=\"ta-left\">Left</th>" in html


def test_unaligned_table_cells_have_no_class():
    html = str(reports.render_markdown("| a | b |\n|---|---|\n| 1 | 2 |\n"))
    assert "<th>a</th>" in html and "<td>1</td>" in html and "class=" not in html


def test_css_defines_alignment_classes():
    from tradingagents.fork.dashboard.app import STATIC_DIR

    css = (STATIC_DIR / "css" / "reports.css").read_text()
    for name in ("ta-left", "ta-center", "ta-right"):
        assert f".md .{name}" in css


@pytest.fixture
def client(tmp_path, monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("the detail page must not fetch prices")

    monkeypatch.setattr(prices, "fetch_bars", boom)
    app = create_app(db_path=tmp_path / "d.db", fork_home=tmp_path / "home", results_dir=tmp_path / "r",
                     now=lambda: NOW)
    return TestClient(app, base_url="http://127.0.0.1")


def test_detail_page_with_cold_cache_makes_no_fetch_and_shows_loading(client):
    res = client.get("/tickers/NVDA/detail")
    assert res.status_code == 200
    assert 'data-state="loading"' in res.text and 'data-src="/tickers/NVDA/ohlcv.json"' in res.text


def test_ohlcv_json_endpoint_still_fetches(client, monkeypatch):
    calls = []
    monkeypatch.setattr(prices, "fetch_bars", lambda s, a, b: calls.append(s) or [])
    res = client.get("/tickers/NVDA/ohlcv.json")
    assert res.status_code == 200 and calls == ["NVDA"]


@pytest.mark.parametrize("symbol", ["-H", "..", ".A", "=X", "A" * 16])
def test_route_symbol_validator_rejects(symbol):
    assert not ticker_detail.SYMBOL_RE.match(symbol)
    assert not watchlist.SYMBOL_RE.match(symbol)


@pytest.mark.parametrize("symbol", ["NVDA", "BRK-B", "BTC-USD", "^GSPC", "EURUSD=X", "0700.HK"])
def test_route_symbol_validator_accepts(symbol):
    assert ticker_detail.SYMBOL_RE.match(symbol)
    assert watchlist.SYMBOL_RE.match(symbol.upper())


def test_detail_route_404s_on_leading_punctuation(client):
    assert client.get("/tickers/-H/detail").status_code == 404
    assert client.get("/tickers/-H/ohlcv.json").status_code == 404
