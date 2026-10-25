"""T1.9: the CLI path (``stream_run``, not ``propagate``) writes fork_usage.json too,
and resets usage at the start of every run. Fully offline, on the e2e fakes."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from cli import main as cli_main
from tests.e2e import fakes
from tests.e2e.test_role_map_e2e import CLAUDE_PM, GROK_SENTIMENT, UsageModel, launcher
from tradingagents.default_config import DEFAULT_CONFIG
from tradingagents.fork.providers import registry

pytestmark = pytest.mark.e2e

ARGS = ["--ticker", fakes.TICKER, "--date", fakes.TRADE_DATE, "--save", "--no-show",
        "--analysts", "market,sentiment,news,fundamentals"]


@pytest.fixture
def cli(monkeypatch, tmp_path):
    """``invoke(fork=True)`` -> (result, usage file path); callable repeatedly."""
    results = tmp_path / "results"
    for key, path in {"results_dir": results, "data_cache_dir": tmp_path / "cache",
                      "memory_log_path": tmp_path / "memory" / "trading_memory.md"}.items():
        monkeypatch.setitem(DEFAULT_CONFIG, key, str(path))
    for name, value in {"TRADINGAGENTS_NO_UPDATE_CHECK": "1", "TRADINGAGENTS_OUTPUT_LANGUAGE": "English",
                        "TRADINGAGENTS_MAX_DEBATE_ROUNDS": "1", "TRADINGAGENTS_MAX_RISK_ROUNDS": "1",
                        "TRADINGAGENTS_LLM_PROVIDER": "openai",
                        "TRADINGAGENTS_QUICK_THINK_LLM": "gpt-6-luna"}.items():
        monkeypatch.setenv(name, value)
    for key, value in {"output_language": "English", "max_debate_rounds": 1, "max_risk_discuss_rounds": 1,
                       "llm_provider": "openai", "quick_think_llm": "gpt-6-luna",
                       "deep_think_llm": "gpt-6-luna"}.items():
        monkeypatch.setitem(DEFAULT_CONFIG, key, value)
    fakes.install_vendor_fixtures(monkeypatch)
    model = fakes.install_fake_llm(monkeypatch, UsageModel())
    monkeypatch.setitem(registry._FACTORIES, "chatgpt",
                        lambda m, *, effort=None, **extra: fakes._Client(model))
    log = tmp_path / "cli.log"
    monkeypatch.setenv("CLAUDE_CODE_BIN", launcher(tmp_path, "claude", CLAUDE_PM, log))
    monkeypatch.setenv("GROK_BIN", launcher(tmp_path, "grok", GROK_SENTIMENT, log))
    usage_file = results / fakes.TICKER / fakes.TRADE_DATE / "fork_usage.json"

    def invoke(fork: bool = True):
        if fork:
            monkeypatch.setenv("TRADINGAGENTS_FORK", "1")
        else:
            monkeypatch.delenv("TRADINGAGENTS_FORK", raising=False)
        return CliRunner().invoke(cli_main.app, ARGS), usage_file

    return invoke


def test_a_cli_run_writes_fork_usage_with_the_propagate_shape(cli):
    result, usage_file = cli()

    assert result.exit_code == 0, result.output
    usage = json.loads(usage_file.read_text())
    roles = usage["roles"]
    assert {e["provider"] for e in roles.values()} == {"chatgpt", "claude_code", "grok_build"}
    assert roles["portfolio_manager"]["provider"] == "claude_code"
    assert (roles["portfolio_manager"]["input_tokens"], roles["portfolio_manager"]["output_tokens"]) == (280, 80)
    assert all({"model", "calls", "wall_ms", "fallback_from"} <= set(e) for e in roles.values())
    assert usage["totals"]["calls"] == sum(e["calls"] for e in roles.values())


def test_usage_is_reset_at_the_start_of_each_cli_run(cli, monkeypatch):
    from tradingagents.graph.trading_graph import TradingAgentsGraph

    original = TradingAgentsGraph.create_run_state

    def seeded(self, *args, **kwargs):
        # What a previous run in this process would have left in the recorder.
        self.graph_setup.role_llm_cache["__fork_usage__"].record(
            "ghost_role", "chatgpt", "m", ok=True, wall_ms=1, input_tokens=9, output_tokens=9)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(TradingAgentsGraph, "create_run_state", seeded)
    result, usage_file = cli()

    assert result.exit_code == 0, result.output
    usage = json.loads(usage_file.read_text())
    assert "ghost_role" not in usage["roles"]
    assert usage["totals"]["calls"] == sum(e["calls"] for e in usage["roles"].values())


def test_two_cli_runs_each_report_only_their_own_calls(cli):
    _, usage_file = cli()
    first = json.loads(usage_file.read_text())["totals"]["calls"]
    _, usage_file = cli()
    assert json.loads(usage_file.read_text())["totals"]["calls"] == first


def test_fork_off_writes_no_usage_file(cli):
    result, usage_file = cli(fork=False)

    assert result.exit_code == 0, result.output
    assert not usage_file.exists()
