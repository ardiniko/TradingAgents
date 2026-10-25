"""T2.4: a BTC-USD analysis through the real CLI entry with the fork on, fully offline.

Crypto runs without the fundamentals analyst (no report section, no fundamentals tool
calls) and is benchmarked against BTC-USD when its decision settles. Every role is
mapped to the scripted model, so no provider is built.
"""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from cli import main as cli_main
from tests.e2e import fakes
from tradingagents.default_config import DEFAULT_CONFIG
from tradingagents.fork.providers import registry
from tradingagents.fork.roles import ROLES
from tradingagents.memory import settlement

pytestmark = pytest.mark.e2e

SYMBOL = "BTC-USD"
FUNDAMENTALS_TOOLS = {"get_fundamentals", "get_balance_sheet", "get_cashflow",
                      "get_income_statement", "get_insider_transactions"}


@pytest.fixture
def run_crypto(monkeypatch, tmp_path):
    """``run(date)`` -> CLI result for BTC-USD; also returns the shared state."""
    for key, path in {"results_dir": tmp_path / "results", "data_cache_dir": tmp_path / "cache",
                      "memory_log_path": tmp_path / "memory" / "trading_memory.md"}.items():
        monkeypatch.setitem(DEFAULT_CONFIG, key, str(path))
    env = {"TRADINGAGENTS_NO_UPDATE_CHECK": "1", "TRADINGAGENTS_OUTPUT_LANGUAGE": "English",
           "TRADINGAGENTS_MAX_DEBATE_ROUNDS": "1", "TRADINGAGENTS_MAX_RISK_ROUNDS": "1",
           "TRADINGAGENTS_LLM_PROVIDER": "openai", "TRADINGAGENTS_QUICK_THINK_LLM": "gpt-6-luna",
           "TRADINGAGENTS_FORK": "1"}
    env.update({f"TRADINGAGENTS_ROLE_{role.upper()}": "chatgpt:gpt-6-luna" for role in ROLES})
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    for key, value in {"output_language": "English", "max_debate_rounds": 1, "max_risk_discuss_rounds": 1,
                       "llm_provider": "openai", "quick_think_llm": "gpt-6-luna",
                       "deep_think_llm": "gpt-6-luna"}.items():
        monkeypatch.setitem(DEFAULT_CONFIG, key, value)

    monkeypatch.setitem(fakes.TOOL_ARGS, "symbol", SYMBOL)
    monkeypatch.setitem(fakes.TOOL_ARGS, "ticker", SYMBOL)
    called = fakes.install_vendor_fixtures(monkeypatch)
    model = fakes.install_fake_llm(monkeypatch)
    monkeypatch.setitem(registry._FACTORIES, "chatgpt", lambda m, *, effort=None, **extra: fakes._Client(model))

    settled_against = []

    def fake_returns(ticker, trade_date, holding_days=5, benchmark="SPY"):
        settled_against.append((ticker, benchmark))
        return 0.02, 0.0, holding_days, trade_date

    monkeypatch.setattr(settlement, "fetch_returns", fake_returns)

    def run(date, analysts="market,sentiment,news"):
        return CliRunner().invoke(cli_main.app, [
            "--ticker", SYMBOL, "--date", date, "--save", "--no-show", "--analysts", analysts])

    return run, called, settled_against, tmp_path


def test_btc_usd_runs_without_the_fundamentals_analyst(run_crypto):
    run, called, _, tmp_path = run_crypto

    result = run(fakes.TRADE_DATE)

    assert result.exit_code == 0, result.output
    assert "Analysis Complete" in result.output
    assert called                                        # market, sentiment and news reached their data
    assert not called & FUNDAMENTALS_TOOLS               # no fundamentals tool calls
    tree = next((tmp_path / "results" / "reports").glob(f"{SYMBOL}_*"))
    assert any((tree / "1_analysts").glob("*.md"))
    assert not list((tree / "1_analysts").glob("*undamentals*"))
    assert "fundamentals_report" not in {p.stem for p in (tmp_path / "results" / SYMBOL / fakes.TRADE_DATE / "reports").glob("*.md")}
    assert "## Fundamentals" not in (tree / "complete_report.md").read_text(encoding="utf-8")


def test_the_decision_settles_against_btc_usd(run_crypto):
    run, _, settled_against, _ = run_crypto

    assert run(fakes.TRADE_DATE).exit_code == 0
    assert settled_against == []                         # nothing was pending for the first run
    second = run("2026-10-20")

    assert second.exit_code == 0, second.output
    assert (SYMBOL, "BTC-USD") in settled_against


def test_a_requested_fundamentals_analyst_is_rejected_by_the_cli_for_crypto(run_crypto):
    """Upstream's CLI refuses fundamentals for a coin outright; the fork's drop covers other entry points."""
    run, _, _, _ = run_crypto

    result = run(fakes.TRADE_DATE, analysts="market,fundamentals")

    assert result.exit_code != 0


def test_the_fork_drops_a_requested_fundamentals_analyst_for_a_coin(run_crypto, tmp_path):
    from tradingagents.graph.trading_graph import TradingAgentsGraph
    _, called, _, _ = run_crypto

    graph = TradingAgentsGraph(["market", "social", "news", "fundamentals"], config=dict(DEFAULT_CONFIG))
    state, _ = graph.propagate(SYMBOL, fakes.TRADE_DATE, asset_type="crypto")

    assert graph.selected_analysts == ("market", "social", "news")
    assert called and not called & FUNDAMENTALS_TOOLS
    assert not state.get("fundamentals_report")


def test_without_the_fork_fundamentals_still_runs(run_crypto, monkeypatch):
    from tradingagents.graph.trading_graph import TradingAgentsGraph
    _, called, _, _ = run_crypto
    monkeypatch.setenv("TRADINGAGENTS_FORK", "")

    graph = TradingAgentsGraph(["market", "social", "news", "fundamentals"], config=dict(DEFAULT_CONFIG))
    graph.propagate(SYMBOL, fakes.TRADE_DATE, asset_type="crypto")

    assert graph.selected_analysts == ("market", "social", "news", "fundamentals")
    assert called & FUNDAMENTALS_TOOLS
