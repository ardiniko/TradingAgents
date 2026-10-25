"""T1.6: the role LLM facade, its fallback chain, the claude_code registry entry, the checkpoint signature."""

import logging

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.runnables import RunnableLambda
from pydantic import BaseModel, Field

from tradingagents.fork import fallback, roles
from tradingagents.fork.errors import (
    ProviderAuthError,
    ProviderError,
    ProviderRateLimited,
    RoleCapabilityError,
)
from tradingagents.fork.providers import registry
from tradingagents.fork.roles import llm_for
from tradingagents.fork.usage import USAGE_KEY

pytestmark = pytest.mark.unit


class Schema(BaseModel):
    answer: str = "x"


class Fake(BaseChatModel):
    """Answers with ``tag`` or raises the error ``fail`` names, for text, tools and structured calls."""

    tag: str = "ok"
    fail: str | None = None
    tools: tuple = ()
    log: list = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "fake"

    def _boom(self):
        self.log.append("call")
        errors = {"rate": ProviderRateLimited(returncode=1), "auth": ProviderAuthError(returncode=1),
                  "generic": ProviderError("boom", 1), "value": ValueError("invalid output")}
        if self.fail:
            raise errors[self.fail]

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self._boom()
        message = AIMessage(content=self.tag, usage_metadata={"input_tokens": 7, "output_tokens": 3, "total_tokens": 10})
        return ChatResult(generations=[ChatGeneration(message=message)])

    def bind_tools(self, tools, **kwargs):
        return self.model_copy(update={"tools": tuple(tools)})

    def with_structured_output(self, schema, **kwargs):
        return RunnableLambda(lambda _: self._boom() or schema(answer=self.tag))


def chain(role="portfolio_manager", **models):
    """RoleLLM over fakes in order; each kwarg is ``provider=Fake(...)``; names starting 'tool_' can do tools."""
    recorder = fallback.usage.UsageRecorder()
    slots = [fallback.Slot(name, f"m-{name}", name.startswith("tool_"), lambda m=m: m) for name, m in models.items()]
    return fallback.RoleLLM(role, slots, recorder), recorder


def cli(**kw):
    return Fake(**kw)


# --- fallback behaviour --------------------------------------------------------------

@pytest.mark.parametrize("fail", ["rate", "auth"])
def test_invoke_falls_back_on_rate_limit_and_auth_errors(fail):
    llm, recorder = chain(claude_code=cli(tag="claude", fail=fail), chatgpt=cli(tag="gpt"))

    assert llm.invoke("hi").content == "gpt"

    entry = recorder.snapshot()["roles"]["portfolio_manager"]
    assert entry["provider"] == "chatgpt" and entry["fallback_from"] == "claude_code"
    assert entry["by_provider"]["claude_code"]["failures"] == 1
    assert entry["calls"] == 1


@pytest.mark.parametrize("fail", ["generic", "value"])
def test_other_errors_do_not_fall_back(fail):
    second = cli(tag="gpt")
    llm, _ = chain(claude_code=cli(fail=fail), chatgpt=second)

    with pytest.raises((ProviderError, ValueError)) as err:
        llm.invoke("hi")

    assert not isinstance(err.value, (ProviderRateLimited, ProviderAuthError))
    assert second.log == []


def test_structured_output_falls_back_and_still_returns_the_schema_object():
    llm, recorder = chain(claude_code=cli(fail="rate"), chatgpt=cli(tag="from-gpt"))

    out = llm.with_structured_output(Schema).invoke("prompt")

    assert out == Schema(answer="from-gpt")
    assert recorder.snapshot()["roles"]["portfolio_manager"]["fallback_from"] == "claude_code"


def test_the_facade_works_inside_a_prompt_pipeline():
    llm, _ = chain(claude_code=cli(fail="auth"), chatgpt=cli(tag="piped"))
    prompt = ChatPromptTemplate.from_messages([("human", "{q}")])

    assert (prompt | llm).invoke({"q": "?"}).content == "piped"
    assert (prompt | llm.with_structured_output(Schema)).invoke({"q": "?"}) == Schema(answer="piped")


def test_all_providers_failing_raises_the_last_typed_error():
    llm, recorder = chain(claude_code=cli(fail="rate"), chatgpt=cli(fail="auth"))

    with pytest.raises(ProviderAuthError):
        llm.invoke("hi")

    assert recorder.snapshot()["roles"]["portfolio_manager"]["failures"] == 2


def test_a_provider_that_cannot_be_built_with_an_auth_error_is_skipped():
    def unavailable():
        raise ProviderAuthError("claude CLI not found")

    recorder = fallback.usage.UsageRecorder()
    slots = [fallback.Slot("claude_code", "opus", False, unavailable),
             fallback.Slot("chatgpt", "gpt", True, lambda: cli(tag="gpt"))]

    assert fallback.RoleLLM("trader", slots, recorder).invoke("hi").content == "gpt"


def test_the_log_names_the_provider_and_category_but_no_error_text(caplog):
    llm, _ = chain(claude_code=cli(fail="rate"), chatgpt=cli(tag="gpt"))
    with caplog.at_level(logging.INFO, logger="tradingagents.fork.fallback"):
        llm.invoke("hi")

    text = caplog.text
    assert "fallback_from=claude_code" in text and "rate_limited" in text
    assert "usage limit" not in text and "rc=" not in text


# --- tools ---------------------------------------------------------------------------

def test_bind_tools_skips_providers_that_cannot_do_tools():
    skipped = cli(tag="cli")
    llm, _ = chain("market_analyst", claude_code=skipped, tool_chatgpt=cli(tag="tools"))

    bound = llm.bind_tools([])

    assert bound.invoke("hi").content == "tools"
    assert skipped.log == []


def test_bind_tools_with_no_capable_provider_fails_clearly():
    llm, _ = chain("market_analyst", claude_code=cli())

    with pytest.raises(RuntimeError, match="market_analyst"):
        llm.bind_tools([]).invoke("hi")


def test_tool_roles_get_only_tool_capable_providers_and_cli_fallbacks_are_rejected():
    llm = llm_for("market_analyst", default_llm=None, config={"fork": {}}, environ={"TRADINGAGENTS_FORK": "1"})
    assert [s.provider for s in llm.slots] == ["chatgpt"]

    config = {"fork": {"roles": {"news_analyst": {"provider": "chatgpt", "model": "m",
                                                  "fallback": [{"provider": "grok_build", "model": "g"}]}}}}
    with pytest.raises(RoleCapabilityError, match="news_analyst"):
        llm_for("news_analyst", default_llm=None, config=config)


# --- llm_for -------------------------------------------------------------------------

def test_llm_for_builds_the_chain_from_the_role_map_lazily():
    built = []

    def make(model, *, effort=None, **extra):
        class Client:
            def get_llm(self_inner):
                built.append(model)
                return Fake(tag=model)
        return Client()

    registry.register("fa", make, supports_tools=False)
    registry.register("fb", make, supports_tools=False)
    try:
        config = {"fork": {"roles": {"trader": {"provider": "fa", "model": "a", "fallback": [
            {"provider": "fb", "model": "b"}, {"provider": "fa", "model": "a"}]}}}}
        cache = {}
        llm = llm_for("trader", default_llm=None, config=config, cache=cache)

        assert isinstance(llm, fallback.RoleLLM) and built == []
        assert [(s.provider, s.model) for s in llm.slots] == [("fa", "a"), ("fb", "b")]   # duplicates dropped
        assert llm.invoke("x").content == "a" and built == ["a"]
        assert llm_for("trader", default_llm=None, config=config, cache=cache) is llm
        assert isinstance(cache[USAGE_KEY], fallback.usage.UsageRecorder)
    finally:
        registry.unregister("fa")
        registry.unregister("fb")


# --- registry: claude_code uses the fork client --------------------------------------

def test_claude_code_registry_entry_builds_the_fork_client(monkeypatch):
    from tradingagents.fork.providers import claude_args

    seen = {}
    monkeypatch.setattr(claude_args, "create_client",
                        lambda model, *, effort=None, **extra: seen.update(model=model, effort=effort, extra=extra) or "client")

    assert registry.get("claude_code")("opus", effort="high", callbacks=["cb"]) == "client"
    assert seen == {"model": "opus", "effort": "high", "extra": {"callbacks": ["cb"]}}
    assert registry.capabilities("claude_code").supports_tools is False


def test_claude_code_registry_client_is_the_isolated_fork_client():
    from tradingagents.fork.providers.claude_args import ForkChatClaudeCode

    llm = registry.get("claude_code")("sonnet", effort="low").get_llm()

    assert isinstance(llm, ForkChatClaudeCode)
    assert "--disable-slash-commands" in llm.extra_args


# --- checkpoint signature ------------------------------------------------------------

def _graph(monkeypatch, tmp_path, **config):
    from tests.e2e import fakes
    from tradingagents.default_config import DEFAULT_CONFIG
    from tradingagents.graph.trading_graph import TradingAgentsGraph

    fakes.install_fake_llm(monkeypatch)
    cfg = {**DEFAULT_CONFIG, "results_dir": str(tmp_path / "r"), "data_cache_dir": str(tmp_path / "c"),
           "memory_log_path": str(tmp_path / "m.md"), **config}
    return TradingAgentsGraph(("market",), config=cfg)


def test_signature_is_unchanged_when_the_fork_is_off(monkeypatch, tmp_path):
    monkeypatch.delenv("TRADINGAGENTS_FORK", raising=False)
    sig = _graph(monkeypatch, tmp_path)._run_signature("stock")
    assert "fork=" not in sig
    assert roles.role_map_signature({}, {}) is None


def test_signature_includes_the_role_map_even_when_enabled_only_by_env(monkeypatch, tmp_path):
    monkeypatch.delenv("TRADINGAGENTS_FORK", raising=False)
    off = _graph(monkeypatch, tmp_path)._run_signature("stock")
    monkeypatch.setenv("TRADINGAGENTS_FORK", "1")
    on = _graph(monkeypatch, tmp_path)._run_signature("stock")
    monkeypatch.setenv("TRADINGAGENTS_ROLE_TRADER", "chatgpt:other-model")
    changed = _graph(monkeypatch, tmp_path)._run_signature("stock")

    assert on != off and "fork=" in on
    assert changed != on and "fork=" in changed
    assert on.startswith(off.split("|settings=")[0])
