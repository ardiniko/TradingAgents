"""T1.6: a full analysis on the default fork role map, fully offline.

chatgpt roles are served by the scripted model (the registry's chatgpt factory is
patched), claude_code and grok_build roles by the fake CLIs in tests/fork/fakes/bin.
Each CLI gets its own launcher script (CLAUDE_CODE_BIN / GROK_BIN) so the two can
replay different fixtures.
"""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from tests.e2e import fakes
from tests.fork.sandbox import FAKES_BIN, FIXTURES_DIR
from tradingagents.default_config import DEFAULT_CONFIG
from tradingagents.fork.providers import registry
from tradingagents.graph.trading_graph import TradingAgentsGraph

pytestmark = pytest.mark.e2e

CLAUDE_PM = fakes.FIXTURES / "cli_claude_pm.json"
GROK_SENTIMENT = fakes.FIXTURES / "cli_grok_sentiment.json"
CLAUDE_RATE_LIMIT = FIXTURES_DIR / "claude_rate_limit.json"


class UsageModel(fakes.ScriptedModel):
    """The scripted model, reporting token usage on every text answer like the real one."""

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        result = super()._generate(messages, stop, run_manager, **kwargs)
        result.generations[0].message.usage_metadata = {"input_tokens": 50, "output_tokens": 10, "total_tokens": 60}
        return result


def launcher(tmp_path: Path, cli: str, fixture: Path, log: Path) -> str:
    """An executable that runs the fake ``cli`` with a fixed fixture; returns its path."""
    path = tmp_path / f"{cli}-launcher"
    path.write_text(f"#!/bin/sh\nFAKE_CLI_SCRIPT='{fixture}' FAKE_CLI_LOG='{log}' exec '{FAKES_BIN / cli}' \"$@\"\n")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


@pytest.fixture
def run_fork(monkeypatch, tmp_path):
    """``run(claude_fixture)`` -> (final_state, signal, usage dict, cli log entries, graph)."""
    called = fakes.install_vendor_fixtures(monkeypatch)
    model = fakes.install_fake_llm(monkeypatch, UsageModel())   # the upstream tiers, unused by fork roles
    monkeypatch.setitem(registry._FACTORIES, "chatgpt",
                        lambda m, *, effort=None, **extra: fakes._Client(model))
    for name, value in {"TRADINGAGENTS_FORK": "1", "TRADINGAGENTS_NO_UPDATE_CHECK": "1"}.items():
        monkeypatch.setenv(name, value)
    results = tmp_path / "results"
    config = {**DEFAULT_CONFIG, "results_dir": str(results), "data_cache_dir": str(tmp_path / "cache"),
              "memory_log_path": str(tmp_path / "memory" / "trading_memory.md"),
              "max_debate_rounds": 1, "max_risk_discuss_rounds": 1}

    def run(claude_fixture: Path = CLAUDE_PM):
        log = tmp_path / "cli.log"
        monkeypatch.setenv("CLAUDE_CODE_BIN", launcher(tmp_path, "claude", claude_fixture, log))
        monkeypatch.setenv("GROK_BIN", launcher(tmp_path, "grok", GROK_SENTIMENT, log))
        graph = TradingAgentsGraph(["market", "social", "news", "fundamentals"], config=config)
        state, signal = graph.propagate(fakes.TICKER, fakes.TRADE_DATE)
        usage_file = results / fakes.TICKER / fakes.TRADE_DATE / "fork_usage.json"
        entries = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return state, signal, json.loads(usage_file.read_text()), entries, graph, called, model

    return run


def test_the_default_role_map_runs_end_to_end_on_all_three_providers(run_fork, tmp_path):
    state, signal, usage, entries, graph, called, model = run_fork()

    # The run completed with the claude fake's rating on the PM, and a report tree exists.
    assert signal == "Hold" and "Claude fake summary." in state["final_trade_decision"]
    assert "Grok fake sentiment narrative." in state["sentiment_report"]
    report = graph.save_reports(state, fakes.TICKER, tmp_path / "report")
    assert report.is_file() and (report.parent / "5_portfolio").is_dir()
    assert "Claude fake summary." in report.read_text(encoding="utf-8")
    assert called                                   # analysts reached their data

    roles = usage["roles"]
    providers = {entry["provider"] for entry in roles.values()}
    assert providers == {"chatgpt", "claude_code", "grok_build"}
    assert roles["portfolio_manager"]["provider"] == "claude_code"
    assert roles["sentiment_analyst"]["provider"] == "grok_build"
    assert roles["market_analyst"]["provider"] == "chatgpt"
    assert all(entry["fallback_from"] is None for entry in roles.values())

    # Tokens: claude's JSON usage (input + both cache kinds), grok's 6-key usage, chatgpt's usage_metadata.
    assert (roles["portfolio_manager"]["input_tokens"], roles["portfolio_manager"]["output_tokens"]) == (280, 80)
    assert (roles["sentiment_analyst"]["input_tokens"], roles["sentiment_analyst"]["output_tokens"]) == (425, 60)
    assert roles["market_analyst"]["input_tokens"] > 0 and roles["market_analyst"]["calls"] >= 2
    assert all(entry["calls"] >= 1 and entry["wall_ms"] >= 0 for entry in roles.values())
    assert usage["totals"]["calls"] == sum(entry["calls"] for entry in roles.values())

    # The CLI providers were driven through the fork clients (isolation flags present).
    by_cli = {e["cli"]: e["argv"] for e in entries}
    assert "--disable-slash-commands" in by_cli["claude"] and "--model" in by_cli["claude"]
    assert set(by_cli) == {"claude", "grok"}


def test_a_rate_limited_claude_falls_back_to_chatgpt_deep(run_fork):
    state, signal, usage, entries, _, _, _ = run_fork(CLAUDE_RATE_LIMIT)

    assert signal == fakes.RATING                     # the scripted chatgpt PM answered
    pm = usage["roles"]["portfolio_manager"]
    assert pm["provider"] == "chatgpt" and pm["model"] == "gpt-6.1-sol"
    assert pm["fallback_from"] == "claude_code"
    assert pm["by_provider"]["claude_code"]["failures"] == 1 and pm["calls"] == 1
    assert any(e["cli"] == "claude" for e in entries)
    # Nothing else moved: the grok role kept its provider, and no raw CLI text reached the file.
    assert usage["roles"]["sentiment_analyst"]["provider"] == "grok_build"
    assert "usage limit" not in json.dumps(usage).lower()
