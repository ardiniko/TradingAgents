"""T5.3: shadow A/B for the final call. Fully offline: fake providers through the fork registry."""

from __future__ import annotations

import logging
import sqlite3

import pytest
from langchain_core.runnables import RunnableLambda

from tradingagents.agents.schemas import PortfolioDecision
from tradingagents.fork import recorder, shadow, store
from tradingagents.fork.providers import registry
from tradingagents.fork.sentiment import collect

DECISION = "**Rating**: Overweight\n\n**Executive Summary**: Add on dips.\n\n**Investment Thesis**: long."
STATE = {
    "final_trade_decision": DECISION, "final_rating": "Overweight", "market_report": "m",
    "sentiment_report": "s", "news_report": "n", "fundamentals_report": "f", "degraded": [],
    "risk_debate_state": {"history": "H-DEBATE", "aggressive_history": "", "conservative_history": "",
                          "neutral_history": "", "latest_speaker": "Neutral", "current_aggressive_response": "",
                          "current_conservative_response": "", "current_neutral_response": "", "count": 3},
    "investment_plan": "PLAN-X", "trader_investment_plan": "TRADE-Y", "past_context": "LESSON-Z",
    "company_of_interest": "AAPL",
}
SPEC = "shadowp:alt-model:high"


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("TRADINGAGENTS_FORK_DB", str(tmp_path / "decisions.db"))
    monkeypatch.delenv(shadow.ENV_SHADOW_PM, raising=False)
    monkeypatch.delenv("TRADINGAGENTS_ROLE_PORTFOLIO_MANAGER", raising=False)
    monkeypatch.setenv("TRADINGAGENTS_FORK", "1")
    monkeypatch.setattr(recorder, "_asset_class", lambda ticker: "equity")
    collect._LAST.clear()


@pytest.fixture
def fake():
    """Registers 'shadowp'; ``calls`` collects (model, effort, prompt); ``mode`` picks the reply."""
    calls: list = []
    mode = {"how": "ok", "rating": "Sell"}

    class Llm:
        def __init__(self, model, effort):
            self.model, self.effort = model, effort

        def with_structured_output(self, schema, **kwargs):
            def run(prompt):
                calls.append((self.model, self.effort, prompt))
                if mode["how"] == "boom":
                    raise RuntimeError("secret provider text")
                return PortfolioDecision(rating=mode["rating"], executive_summary="Cut it.",
                                         investment_thesis="Weak.")
            return RunnableLambda(run)

    class Client:
        def __init__(self, model, effort):
            self.model, self.effort = model, effort

        def get_llm(self):
            return Llm(self.model, self.effort)

    registry.register("shadowp", lambda model, *, effort=None, **extra: Client(model, effort), supports_tools=False)
    yield calls, mode
    registry.unregister("shadowp")


def rows(sql, args=()):
    import os

    conn = sqlite3.connect(os.environ["TRADINGAGENTS_FORK_DB"])
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def cfg(value=SPEC):
    return {"fork": {"shadow": {"portfolio_manager": value}}}


# --- spec parsing -------------------------------------------------------------------------------

def test_off_by_default():
    assert shadow.shadow_spec({}, {}) is None
    assert shadow.shadow_spec({"fork": {"roles": {}}}, {}) is None
    assert shadow.shadow_spec({"fork": {"shadow": {"portfolio_manager": "  "}}}, {}) is None


def test_spec_from_config_and_env_wins(fake):
    spec = shadow.shadow_spec(cfg(), {})
    assert (spec.provider, spec.model, spec.effort, spec.fallback) == ("shadowp", "alt-model", "high", ())
    env = {shadow.ENV_SHADOW_PM: "shadowp:other"}
    assert shadow.shadow_spec(cfg(), env).model == "other"
    assert shadow.shadow_spec({}, env).effort is None


def test_malformed_or_unknown_provider_rejected(fake):
    with pytest.raises(ValueError):
        shadow.shadow_spec(cfg("just-a-model"), {})
    with pytest.raises(ValueError):
        shadow.shadow_spec(cfg("nonesuch:m"), {})


# --- re-invoking the PM -------------------------------------------------------------------------

def test_pm_reinvoked_with_identical_inputs_on_the_shadow_provider(fake):
    calls, _ = fake
    result = shadow.run_shadow_pm({"fork": {}}, STATE, shadow.shadow_spec(cfg(), {}), {})
    assert result.rating == "Sell" and "Cut it." in result.decision
    ((model, effort, prompt),) = calls
    assert (model, effort) == ("alt-model", "high")
    for needle in ("H-DEBATE", "PLAN-X", "TRADE-Y", "LESSON-Z"):
        assert needle in prompt
    assert set(result.usage["roles"]) == {shadow.SHADOW_ROLE}
    assert result.usage["roles"][shadow.SHADOW_ROLE]["provider"] == "shadowp"


def test_run_restores_the_active_usage_recorder(fake):
    from tradingagents.fork import usage

    sentinel = usage.UsageRecorder()
    usage.set_active(sentinel)
    shadow.run_shadow_pm({"fork": {}}, STATE, shadow.shadow_spec(cfg(), {}), {})
    assert usage._ACTIVE is sentinel
    usage.set_active(None)


def test_real_pm_role_override_does_not_leak_into_shadow(fake):
    calls, _ = fake
    env = {"TRADINGAGENTS_ROLE_PORTFOLIO_MANAGER": "claude_code:opus"}
    shadow.run_shadow_pm(cfg(), STATE, shadow.shadow_spec(cfg(), {}), env)
    assert calls[0][0] == "alt-model"


# --- through record_analysis --------------------------------------------------------------------

def test_off_means_one_decision_and_no_extra_calls(fake):
    calls, _ = fake
    assert recorder.record_analysis({}, "AAPL", "2026-10-01", STATE) is not None
    assert calls == []
    assert [r["shadow"] for r in rows("SELECT shadow FROM decisions")] == [0]


def test_record_analysis_writes_main_and_shadow_rows(fake):
    calls, _ = fake
    main_id = recorder.record_analysis(cfg(), "AAPL", "2026-10-01", STATE)
    decisions = rows("SELECT * FROM decisions ORDER BY id")
    assert len(decisions) == 2 and len(calls) == 1
    main, shadowed = decisions
    assert main["id"] == main_id and main["shadow"] == 0 and main["rating"] == "Overweight"
    assert shadowed["shadow"] == 1 and shadowed["rating"] == "Sell"
    for key in ("run_id", "ticker", "trade_date", "inputs_hash"):
        assert main[key] == shadowed[key] and main[key]
    assert '"shadowp"' in shadowed["role_map"] and "alt-model" in shadowed["role_map"]
    calls_by_role = {r["role"]: r for r in rows("SELECT * FROM role_calls")}
    assert calls_by_role[shadow.SHADOW_ROLE]["decision_id"] == shadowed["id"]
    assert calls_by_role[shadow.SHADOW_ROLE]["provider"] == "shadowp"
    assert calls_by_role[shadow.SHADOW_ROLE]["effort"] == "high"
    conn = store.connect()
    try:
        latest = store.latest_decision_per_ticker(conn)
        assert [d.id for d in latest] == [main_id]
        assert {d.id for d in store.latest_decision_per_ticker(conn, include_shadow=True)} == {shadowed["id"]}
    finally:
        conn.close()


def test_shadow_shares_the_main_decisions_decided_at(fake, monkeypatch):
    from itertools import count

    from tradingagents.fork.store import api

    ticks = count()   # every stamp differs, so a shadow that stamps itself cannot match the main row
    monkeypatch.setattr(api, "now_iso", lambda: f"2026-10-25T08:00:{next(ticks):02d}")
    recorder.record_analysis(cfg(), "AAPL", "2026-10-23", STATE)
    main, shadowed = rows("SELECT * FROM decisions ORDER BY id")
    assert main["shadow"] == 0 and shadowed["shadow"] == 1
    assert main["decided_at"] == shadowed["decided_at"]


def test_env_activation(fake, monkeypatch):
    monkeypatch.setenv(shadow.ENV_SHADOW_PM, "shadowp:envm")
    recorder.record_analysis({}, "AAPL", "2026-10-01", STATE)
    assert [r["shadow"] for r in rows("SELECT shadow FROM decisions ORDER BY id")] == [0, 1]
    assert "envm" in rows("SELECT role_map FROM decisions WHERE shadow = 1")[0]["role_map"]


def test_shadow_failure_never_affects_main_and_logs_category_only(fake, caplog):
    _, mode = fake
    mode["how"] = "boom"
    with caplog.at_level(logging.WARNING):
        main_id = recorder.record_analysis(cfg(), "AAPL", "2026-10-01", STATE)
    assert main_id is not None
    assert [r["shadow"] for r in rows("SELECT shadow FROM decisions")] == [0]
    assert rows("SELECT status FROM runs")[0]["status"] == "ok"
    mine = " ".join(r.getMessage() for r in caplog.records if r.name == "tradingagents.fork.shadow")
    assert "shadow_error" in mine and "secret provider text" not in mine   # (upstream's own log is not ours)


def test_bad_spec_is_skipped_quietly(fake, caplog):
    with caplog.at_level(logging.WARNING):
        assert recorder.record_analysis(cfg("nonesuch:m"), "AAPL", "2026-10-01", STATE) is not None
    assert [r["shadow"] for r in rows("SELECT shadow FROM decisions")] == [0]
    assert "shadow_spec_invalid" in caplog.text


def test_shadow_rows_stay_out_of_main_listing(fake):
    recorder.record_analysis(cfg(), "AAPL", "2026-10-01", STATE)
    conn = store.connect()
    try:
        assert all(not d.shadow for d in store.latest_decision_per_ticker(conn, include_shadow=False))
    finally:
        conn.close()
