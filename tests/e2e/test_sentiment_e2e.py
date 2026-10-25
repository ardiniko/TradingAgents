"""T2.3: the sentiment section carries X + retail data, or the degraded flag, through the real CLI.

The fork is on with the default role map (chatgpt via the scripted model, claude/grok roles via
the fake CLIs). ``collect.fetch_x_sentiment`` and ``retail.collect`` are patched with canned
results: one fake grok binary cannot serve both the sentiment role and the X fetch.
"""

from __future__ import annotations

import stat

import pytest
from typer.testing import CliRunner

from cli import main as cli_main
from tests.e2e import fakes
from tests.fork.sandbox import FAKES_BIN
from tradingagents.default_config import DEFAULT_CONFIG
from tradingagents.fork.providers import registry
from tradingagents.fork.sentiment import collect, retail
from tradingagents.fork.sentiment.schemas import XSentiment
from tradingagents.graph.trading_graph import TradingAgentsGraph

pytestmark = pytest.mark.e2e

NOW = "2026-10-25T10:00:00Z"
OK = {"status": "ok", "fetched_at": NOW}


def canned_x(down=False):
    if down:
        return XSentiment(status="unavailable", reason="timeout", fetched_at=NOW, cashtag="$AAPL")
    return XSentiment(status="ok", fetched_at=NOW, cashtag="$AAPL", score=0.37,
                      post_volume_trend="rising", themes=["services growth", "buyback"])


def canned_retail():
    return retail.RetailSummary(
        symbol="AAPL", trade_date=fakes.TRADE_DATE,
        stocktwits=retail.StockTwitsPart(message_count=40, bullish=24, bearish=6, unlabeled=10,
                                         bullish_ratio=0.8, latest_ts=NOW, **OK),
        reddit=retail.RedditPart(mentions={"stocks": 3}, latest_ts="2026-10-24", **OK),
        apewisdom=retail.ApePart(ranked=True, rank=7, mentions=120, **OK),
    )


def launcher(tmp_path, cli, fixture, log):
    path = tmp_path / f"{cli}-launcher"
    path.write_text(f"#!/bin/sh\nFAKE_CLI_SCRIPT='{fixture}' FAKE_CLI_LOG='{log}' exec '{FAKES_BIN / cli}' \"$@\"\n")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


@pytest.fixture
def run_cli(monkeypatch, tmp_path):
    """``run(x_down)`` -> (cli result, final state, the X/retail call spies, tmp_path)."""
    for key, path in {"results_dir": tmp_path / "results", "data_cache_dir": tmp_path / "cache",
                      "memory_log_path": tmp_path / "memory" / "trading_memory.md"}.items():
        monkeypatch.setitem(DEFAULT_CONFIG, key, str(path))
    env = {"TRADINGAGENTS_NO_UPDATE_CHECK": "1", "TRADINGAGENTS_OUTPUT_LANGUAGE": "English",
           "TRADINGAGENTS_MAX_DEBATE_ROUNDS": "1", "TRADINGAGENTS_MAX_RISK_ROUNDS": "1",
           "TRADINGAGENTS_LLM_PROVIDER": "openai", "TRADINGAGENTS_QUICK_THINK_LLM": "gpt-6-luna",
           "TRADINGAGENTS_FORK": "1",
           "CLAUDE_CODE_BIN": launcher(tmp_path, "claude", fakes.FIXTURES / "cli_claude_pm.json", tmp_path / "cli.log"),
           "GROK_BIN": launcher(tmp_path, "grok", fakes.FIXTURES / "cli_grok_sentiment.json", tmp_path / "cli.log")}
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    for key, value in {"output_language": "English", "max_debate_rounds": 1, "max_risk_discuss_rounds": 1,
                       "llm_provider": "openai", "quick_think_llm": "gpt-6-luna",
                       "deep_think_llm": "gpt-6-luna"}.items():
        monkeypatch.setitem(DEFAULT_CONFIG, key, value)

    fakes.install_vendor_fixtures(monkeypatch)
    model = fakes.install_fake_llm(monkeypatch)
    monkeypatch.setitem(registry._FACTORIES, "chatgpt", lambda m, *, effort=None, **extra: fakes._Client(model))

    calls = {"x": [], "retail": []}
    monkeypatch.setattr(collect, "is_historical", lambda d: False)   # the fixture date is in the past

    def run(x_down=False):
        def fake_x(symbol, trade_date, *, cashtag=None, now=None):
            calls["x"].append(cashtag)
            return canned_x(x_down)

        def fake_retail(symbol, trade_date):
            calls["retail"].append(symbol)
            return canned_retail()

        monkeypatch.setattr(collect, "fetch_x_sentiment", fake_x)
        monkeypatch.setattr(collect.retail, "collect", fake_retail)

        finals = []
        real = TradingAgentsGraph.record_decision

        def spy(self, company_name, trade_date, final_state):
            finals.append(final_state)
            return real(self, company_name, trade_date, final_state)

        monkeypatch.setattr(TradingAgentsGraph, "record_decision", spy)
        result = CliRunner().invoke(cli_main.app, [
            "--ticker", fakes.TICKER, "--date", fakes.TRADE_DATE, "--save", "--no-show",
            "--analysts", "market,sentiment,news,fundamentals"])
        return result, (finals[-1] if finals else {}), calls, tmp_path

    return run


def section(tmp_path) -> str:
    saved = list((tmp_path / "results" / "reports").glob(f"{fakes.TICKER}_*"))
    assert len(saved) == 1
    return (saved[0] / "1_analysts" / "sentiment.md").read_text(encoding="utf-8")


def test_the_sentiment_section_carries_x_and_retail_data(run_cli):
    result, state, calls, tmp_path = run_cli()

    assert result.exit_code == 0, result.output
    assert calls == {"x": ["$AAPL"], "retail": ["AAPL"]}
    text = section(tmp_path)
    # X: numbers only; theme text must not reach the report (T2.9 advisor gate)
    assert "score +0.37" in text and "2 themes" in text and "services growth" not in text and "buyback" not in text
    assert "80% bullish of 30 tagged" in text and "r/stocks 3" in text and "rank 7" in text   # retail
    assert state["degraded"] == []


def test_grok_down_completes_and_records_the_degraded_flag(run_cli):
    result, state, _, tmp_path = run_cli(x_down=True)

    assert result.exit_code == 0, result.output
    assert "Analysis Complete" in result.output
    assert state["degraded"] == ["grok_unavailable"]
    assert state["final_trade_decision"]
    text = section(tmp_path)
    assert "grok_unavailable" in text and "X sentiment unavailable" in text
