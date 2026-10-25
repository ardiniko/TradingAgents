"""One on-demand analysis through the real CLI entry point, fully offline (T0.2).

Typer's CliRunner drives ``cli.main:app`` in-process through the whole upstream
graph. A scripted chat model stands in for the LLM and recorded fixtures for every
data vendor; the autouse ``_no_network`` fixture stays in force.
"""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from cli import main as cli_main
from tests.e2e import fakes
from tradingagents.default_config import DEFAULT_CONFIG

pytestmark = pytest.mark.e2e

TOOL_METHODS = {"get_stock_data", "get_indicators", "get_news", "get_global_news",
                "get_macro_indicators", "get_prediction_markets", "get_fundamentals",
                "get_balance_sheet", "get_cashflow", "get_income_statement",
                "get_insider_transactions", "ohlcv"}


@pytest.fixture
def run_cli(monkeypatch, tmp_path):
    """Run the CLI offline with every output path under tmp_path."""
    paths = {"results_dir": tmp_path / "results", "data_cache_dir": tmp_path / "cache",
             "memory_log_path": tmp_path / "memory" / "trading_memory.md"}
    for key, path in paths.items():
        monkeypatch.setitem(DEFAULT_CONFIG, key, str(path))
    # The environment answers every setup question, as in an unattended run.
    for name, value in {
        "TRADINGAGENTS_NO_UPDATE_CHECK": "1",
        "TRADINGAGENTS_OUTPUT_LANGUAGE": "English",
        "TRADINGAGENTS_MAX_DEBATE_ROUNDS": "1",
        "TRADINGAGENTS_MAX_RISK_ROUNDS": "1",
        "TRADINGAGENTS_LLM_PROVIDER": "openai",
        "TRADINGAGENTS_QUICK_THINK_LLM": "gpt-6-luna",
    }.items():
        monkeypatch.setenv(name, value)
    for key, value in {"output_language": "English", "max_debate_rounds": 1,
                       "max_risk_discuss_rounds": 1, "llm_provider": "openai",
                       "quick_think_llm": "gpt-6-luna", "deep_think_llm": "gpt-6-luna"}.items():
        monkeypatch.setitem(DEFAULT_CONFIG, key, value)

    called = fakes.install_vendor_fixtures(monkeypatch)
    model = fakes.install_fake_llm(monkeypatch)

    result = CliRunner().invoke(cli_main.app, [
        "--ticker", fakes.TICKER, "--date", fakes.TRADE_DATE, "--save", "--no-show",
        "--analysts", "market,sentiment,news,fundamentals"])
    return result, called, model, tmp_path


def test_the_cli_runs_the_whole_graph_offline(run_cli):
    result, called, model, _ = run_cli

    assert result.exit_code == 0, result.output
    assert "Analysis Complete" in result.output
    assert called == TOOL_METHODS      # every analyst reached its data through the fixtures
    assert len(model.calls) > 10       # analysts, debates, trader, risk team, manager


def test_the_report_tree_and_html_page_are_saved(run_cli):
    result, _, _, tmp_path = run_cli

    saved = list((tmp_path / "results" / "reports").glob(f"{fakes.TICKER}_*"))
    assert len(saved) == 1, result.output
    tree = saved[0]
    for part in ("1_analysts", "2_research", "3_trading", "4_risk", "5_portfolio"):
        assert any((tree / part).glob("*.md")), part
    assert "Scripted" in (tree / "complete_report.md").read_text(encoding="utf-8")
    page = (tree / "complete_report.html").read_text(encoding="utf-8")
    assert page.lstrip().lower().startswith("<!doctype html")
    assert fakes.RATING in page
    # The run's own log stays under the (tmp) results dir as well.
    assert (tmp_path / "results" / fakes.TICKER / fakes.TRADE_DATE / "message_tool.log").is_file()


def test_the_final_rating_is_parsed_and_logged(run_cli):
    result, _, _, tmp_path = run_cli

    assert result.exit_code == 0, result.output
    assert "No rating could be read" not in result.output
    log = (tmp_path / "memory" / "trading_memory.md").read_text(encoding="utf-8")
    assert fakes.TICKER in log and fakes.TRADE_DATE in log and fakes.RATING in log
