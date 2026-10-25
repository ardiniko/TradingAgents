"""Shared offline doubles for the E2E suite; later E2E tasks extend these.

* ``ScriptedModel``: a deterministic tool-calling chat model. Every tool bound to
  it is called once (arguments filled from ``TOOL_ARGS``), then it answers with
  ``TEXT``; ``with_structured_output`` returns the canned object for the schema.
* ``install_vendor_fixtures``: points every data vendor at ``tests/e2e/fixtures/``.
* ``install_fake_llm``: makes the graph build its chat models from the scripted one.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableLambda
from pydantic import Field

from tradingagents.agents import context, schemas
from tradingagents.agents.analysts import sentiment_analyst
from tradingagents.dataflows import router
from tradingagents.dataflows.vendors.yahoo import market as yahoo_market, snapshot
from tradingagents.graph import trading_graph

FIXTURES = Path(__file__).parent / "fixtures"

TICKER = "AAPL"
TRADE_DATE = "2026-10-01"
RATING = "Overweight"

# Free-text readers find the PM's labelled rating and the trader's closing line.
TEXT = f"Scripted analysis.\n\n**Rating**: {RATING}\n\nFINAL TRANSACTION PROPOSAL: **BUY**"

STRUCTURED = {
    schemas.ResearchPlan: schemas.ResearchPlan(
        recommendation=schemas.PortfolioRating.OVERWEIGHT, rationale="r", strategic_actions="a"),
    schemas.TraderProposal: schemas.TraderProposal(action=schemas.TraderAction.BUY, reasoning="r"),
    schemas.PortfolioDecision: schemas.PortfolioDecision(
        rating=schemas.PortfolioRating.OVERWEIGHT, executive_summary="Scripted summary.",
        investment_thesis="Scripted thesis."),
    schemas.SentimentReport: schemas.SentimentReport(
        overall_band=schemas.SentimentBand.NEUTRAL, overall_score=5.0, confidence="low",
        narrative="Scripted sentiment."),
}

TOOL_ARGS = {"symbol": TICKER, "ticker": TICKER, "curr_date": TRADE_DATE,
             "start_date": "2026-09-24", "end_date": TRADE_DATE, "indicator": "rsi",
             "topic": "Fed rate cut", "freq": "quarterly"}


class ScriptedModel(BaseChatModel):
    """Calls every bound tool once, then answers with ``text``. Deterministic."""

    text: str = TEXT
    structured: dict = Field(default_factory=lambda: dict(STRUCTURED))
    tools: tuple = ()
    calls: list = Field(default_factory=list)   # shared across bound copies

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools, **kwargs):
        return self.model_copy(update={"tools": tuple(tools)})

    def with_structured_output(self, schema, **kwargs):
        return RunnableLambda(lambda _: self.calls.append("structured") or self.structured[schema])

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        self.calls.append("chat")
        if self.tools and not isinstance(messages[-1], ToolMessage):
            calls = [{"name": t.name, "id": f"call_{i}",
                      "args": {k: v for k, v in TOOL_ARGS.items()
                               if k in t.tool_call_schema.model_json_schema()["properties"]}}
                     for i, t in enumerate(self.tools)]
            message = AIMessage(content="", tool_calls=calls)
        else:
            message = AIMessage(content=self.text)
        return ChatResult(generations=[ChatGeneration(message=message)])


class _Client:
    def __init__(self, model):
        self.model = model

    def get_llm(self):
        return self.model


def install_fake_llm(monkeypatch, model: BaseChatModel | None = None) -> BaseChatModel:
    """Every tier of every graph is built from ``model`` (default: a ScriptedModel)."""
    model = model or ScriptedModel()
    monkeypatch.setattr(trading_graph, "create_tier_client", lambda config, tier, **k: _Client(model))
    return model


def fixture_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def install_vendor_fixtures(monkeypatch) -> set[str]:
    """Every vendor answers from tests/e2e/fixtures/<method>.txt; returns the methods called."""
    called: set[str] = set()

    def reader(method):
        text = fixture_text(f"{method}.txt")
        return lambda *a, **k: called.add(method) or text

    for method, vendors in router.VENDOR_METHODS.items():
        for vendor in vendors:
            monkeypatch.setitem(vendors, vendor, reader(method))

    prices = pd.read_csv(FIXTURES / "ohlcv.csv", parse_dates=["Date"])
    monkeypatch.setattr(snapshot, "load_ohlcv", lambda *a, **k: called.add("ohlcv") or prices.copy())
    posts = fixture_text("social_posts.txt")
    monkeypatch.setattr(sentiment_analyst, "fetch_stocktwits_messages", lambda *a, **k: posts)
    monkeypatch.setattr(sentiment_analyst, "fetch_reddit_posts", lambda *a, **k: posts)
    monkeypatch.setattr(yahoo_market.yf, "Ticker",
                        lambda s: type("T", (), {"info": {"longName": "Apple Inc."}})())
    context._identity.cache_clear()
    return called
