"""T1.2: role map, llm_for(role) seam, capability validation, provider registry."""

from types import SimpleNamespace

import pytest

from tradingagents.fork import config as fork_config, roles
from tradingagents.fork.errors import (
    ProviderAuthError,
    ProviderError,
    ProviderRateLimited,
    RoleCapabilityError,
)
from tradingagents.fork.providers import registry
from tradingagents.fork.roles import DEFAULT_ROLE_MAP, TOOL_ROLES, RoleSpec, llm_for

QUICK, DEEP = "gpt-6-luna", "gpt-6.1-sol"

# ARCHITECTURE.md "Default role map" (lean, owner decision 2026-10-25).
EXPECTED_DEFAULTS = {
    "market_analyst": ("chatgpt", QUICK, []),
    "news_analyst": ("chatgpt", QUICK, []),
    "fundamentals_analyst": ("chatgpt", QUICK, []),
    "sentiment_analyst": ("grok_build", "grok-4.7", [("chatgpt", QUICK)]),
    "bull_researcher": ("chatgpt", QUICK, [("claude_code", "sonnet")]),
    "bear_researcher": ("chatgpt", QUICK, [("claude_code", "sonnet")]),
    "research_manager": ("chatgpt", DEEP, [("claude_code", "opus")]),
    "trader": ("chatgpt", DEEP, [("claude_code", "opus")]),
    "aggressive_debator": ("chatgpt", QUICK, [("claude_code", "sonnet")]),
    "conservative_debator": ("chatgpt", QUICK, [("claude_code", "sonnet")]),
    "neutral_debator": ("chatgpt", QUICK, [("claude_code", "sonnet")]),
    "portfolio_manager": ("claude_code", "opus", [("chatgpt", DEEP)]),
    "memory_reflection": ("chatgpt", QUICK, []),
}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    import os

    for name in list(os.environ):
        if name.upper().startswith(("TRADINGAGENTS_ROLE_", "TRADINGAGENTS_FORK")):
            monkeypatch.delenv(name)


@pytest.fixture
def fake_provider():
    """A tool-capable fake provider registered as 'fakep'; yields the list of builds."""
    builds = []

    class Client:
        def __init__(self, model, effort, extra):
            self.model, self.effort, self.extra = model, effort, extra

        def get_llm(self):
            llm = SimpleNamespace(model=self.model, effort=self.effort, extra=self.extra)
            builds.append(llm)
            return llm

    def make(model, *, effort=None, **extra):
        return Client(model, effort, extra)

    registry.register("fakep", make, supports_tools=True)
    yield builds
    registry.unregister("fakep")


def fork_cfg(**roles_):
    return {"fork": {"roles": roles_}}


# --- upstream parity -----------------------------------------------------------------

@pytest.mark.unit
@pytest.mark.parametrize("config", [{}, {"fork": None}, {"fork": {}}, {"llm_provider": "openai"}])
def test_llm_for_returns_the_identical_default_object_when_fork_is_off(config):
    default = object()
    for role in roles.ROLES:
        assert llm_for(role, default_llm=default, config=config) is default


@pytest.mark.unit
def test_env_flag_alone_enables_the_fork(monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_FORK", "1")
    loaded = fork_config.load_fork_config({}, __import__("os").environ)
    assert loaded is not None
    assert loaded.roles == DEFAULT_ROLE_MAP


@pytest.mark.unit
def test_load_fork_config_is_none_when_off():
    assert fork_config.load_fork_config({}, {}) is None
    assert fork_config.load_fork_config({"fork": {}}, {"TRADINGAGENTS_FORK": ""}) is None
    assert fork_config.load_fork_config({}, {"TRADINGAGENTS_FORK": "0"}) is None


# --- the role list and the default map -----------------------------------------------

@pytest.mark.unit
def test_roles_are_every_llm_node_and_tool_roles_are_the_three_tool_analysts():
    assert set(roles.ROLES) == set(EXPECTED_DEFAULTS)
    assert frozenset({"market_analyst", "news_analyst", "fundamentals_analyst"}) == TOOL_ROLES


@pytest.mark.unit
def test_default_role_map_equals_the_architecture_table():
    assert set(DEFAULT_ROLE_MAP) == set(EXPECTED_DEFAULTS)
    for role, (provider, model, fallback) in EXPECTED_DEFAULTS.items():
        spec = DEFAULT_ROLE_MAP[role]
        assert (spec.provider, spec.model) == (provider, model), role
        assert [(f.provider, f.model) for f in spec.fallback] == fallback, role
        assert spec.effort is None


@pytest.mark.unit
def test_default_map_passes_capability_validation():
    roles.validate_roles(DEFAULT_ROLE_MAP)


@pytest.mark.unit
def test_default_chatgpt_ids_are_in_the_provider_model_list():
    listed = [("GPT-6.1-Sol", DEEP), ("GPT-6-Luna", QUICK), ("GPT-6-Sol", "gpt-6-sol")]
    assert fork_config.validate_chatgpt_models(DEFAULT_ROLE_MAP, list_models=lambda: listed) == []


@pytest.mark.unit
def test_unknown_chatgpt_ids_are_reported_with_their_roles():
    listed = [("GPT-6-Luna", QUICK)]
    problems = fork_config.validate_chatgpt_models(DEFAULT_ROLE_MAP, list_models=lambda: listed)
    assert any("trader" in p and DEEP in p for p in problems)
    assert not any("market_analyst" in p for p in problems)


# --- config and env overlay ----------------------------------------------------------

@pytest.mark.unit
def test_config_roles_overlay_the_defaults_with_dicts_and_strings():
    config = fork_cfg(
        trader={"provider": "claude_code", "model": "opus", "effort": "high",
                "fallback": [{"provider": "chatgpt", "model": QUICK}, "claude_code:sonnet:low"]},
        news_analyst="chatgpt:gpt-6-sol:medium",
    )
    loaded = fork_config.load_fork_config(config, {})
    trader = loaded.roles["trader"]
    assert (trader.provider, trader.model, trader.effort) == ("claude_code", "opus", "high")
    assert [(f.provider, f.model, f.effort) for f in trader.fallback] == [
        ("chatgpt", QUICK, None), ("claude_code", "sonnet", "low")]
    news = loaded.roles["news_analyst"]
    assert (news.provider, news.model, news.effort) == ("chatgpt", "gpt-6-sol", "medium")
    assert loaded.roles["bull_researcher"] == DEFAULT_ROLE_MAP["bull_researcher"]


@pytest.mark.unit
def test_every_role_can_be_mapped_in_config():
    config = fork_cfg(**{r: {"provider": "chatgpt", "model": "m", "fallback": []} for r in roles.ROLES})
    loaded = fork_config.load_fork_config(config, {})
    assert all(spec.model == "m" and spec.fallback == () for spec in loaded.roles.values())


@pytest.mark.unit
def test_env_overrides_config_case_insensitively():
    config = fork_cfg(trader={"provider": "chatgpt", "model": "from-config"})
    environ = {
        "TRADINGAGENTS_ROLE_TRADER": "claude_code:opus:high",
        "tradingagents_role_Bull_Researcher": "chatgpt:gpt-6-sol",
    }
    loaded = fork_config.load_fork_config(config, environ)
    t = loaded.roles["trader"]
    assert (t.provider, t.model, t.effort) == ("claude_code", "opus", "high")
    b = loaded.roles["bull_researcher"]
    assert (b.provider, b.model, b.effort) == ("chatgpt", "gpt-6-sol", None)
    assert b.fallback == DEFAULT_ROLE_MAP["bull_researcher"].fallback


@pytest.mark.unit
def test_env_alone_enables_nothing_without_the_flag_but_applies_when_enabled():
    environ = {"TRADINGAGENTS_ROLE_TRADER": "chatgpt:gpt-6-sol"}
    assert fork_config.load_fork_config({}, environ) is None
    on = fork_config.load_fork_config({}, {**environ, "TRADINGAGENTS_FORK": "1"})
    assert on.roles["trader"].model == "gpt-6-sol"


@pytest.mark.unit
@pytest.mark.parametrize("value", ["chatgpt", ":model", "chatgpt:", "a:b:c:d"])
def test_invalid_env_values_raise_a_clear_error(value):
    with pytest.raises(ValueError, match="TRADINGAGENTS_ROLE_TRADER"):
        fork_config.load_fork_config({"fork": {"roles": {}}}, {"TRADINGAGENTS_ROLE_TRADER": value})


@pytest.mark.unit
def test_unknown_roles_are_rejected_in_env_and_config():
    with pytest.raises(ValueError, match="no_such_role"):
        fork_config.load_fork_config({"fork": {}}, {"TRADINGAGENTS_FORK": "1",
                                                    "TRADINGAGENTS_ROLE_NO_SUCH_ROLE": "chatgpt:x"})
    with pytest.raises(ValueError, match="no_such_role"):
        fork_config.load_fork_config(fork_cfg(no_such_role="chatgpt:x"), {})


@pytest.mark.unit
def test_incomplete_config_role_is_rejected():
    with pytest.raises(ValueError, match="trader"):
        fork_config.load_fork_config(fork_cfg(trader={"provider": "chatgpt"}), {})


# --- capability validation -----------------------------------------------------------

@pytest.mark.unit
@pytest.mark.parametrize("role", sorted(TOOL_ROLES))
@pytest.mark.parametrize("provider,model", [("claude_code", "opus"), ("grok_build", "grok-4.7")])
def test_tool_role_on_a_cli_provider_is_rejected_naming_the_role(role, provider, model):
    config = fork_cfg(**{role: {"provider": provider, "model": model}})
    with pytest.raises(RoleCapabilityError, match=role) as err:
        llm_for(role, default_llm=object(), config=config)
    assert provider in str(err.value)
    assert isinstance(err.value, ValueError)


@pytest.mark.unit
def test_tool_role_with_a_cli_fallback_is_rejected_too():
    config = fork_cfg(market_analyst={"provider": "chatgpt", "model": QUICK,
                                      "fallback": [{"provider": "claude_code", "model": "sonnet"}]})
    with pytest.raises(RoleCapabilityError, match="market_analyst"):
        llm_for("market_analyst", default_llm=object(), config=config)


@pytest.mark.unit
def test_cli_providers_are_fine_for_non_tool_roles():
    roles.validate_roles({"trader": RoleSpec("claude_code", "opus")})


@pytest.mark.unit
def test_env_override_to_a_cli_provider_is_rejected_at_llm_for():
    config = {"fork": {"roles": {}}}
    # llm_for reads os.environ; pass the same mapping explicitly.
    with pytest.raises(RoleCapabilityError, match="news_analyst"):
        llm_for("news_analyst", default_llm=object(), config=config,
                environ={"TRADINGAGENTS_ROLE_NEWS_ANALYST": "grok_build:grok-4.7"})


# --- llm_for through the registry ----------------------------------------------------

@pytest.mark.unit
def test_llm_for_builds_from_the_registry_and_caches(fake_provider):
    config = fork_cfg(trader={"provider": "fakep", "model": "m1", "effort": "high"})
    cache, extra = {}, {"callbacks": ["cb"]}
    a = llm_for("trader", default_llm="DEFAULT", config=config, cache=cache, extra=extra)
    b = llm_for("trader", default_llm="DEFAULT", config=config, cache=cache, extra=extra)
    assert a is b and a is not None and a != "DEFAULT"
    assert (a.model, a.effort, a.extra) == ("m1", "high", {"callbacks": ["cb"]})
    assert len(fake_provider) == 1


@pytest.mark.unit
def test_roles_with_the_same_spec_share_one_llm(fake_provider):
    spec = {"provider": "fakep", "model": "m"}
    config = fork_cfg(bull_researcher=spec, bear_researcher=spec)
    cache = {}
    a = llm_for("bull_researcher", default_llm=None, config=config, cache=cache)
    b = llm_for("bear_researcher", default_llm=None, config=config, cache=cache)
    # T1.6: each role has its own facade (per-role usage); the chat model behind is shared.
    assert a is not b and a.slots[0].get() is b.slots[0].get()
    assert len(fake_provider) == 1


# --- registry ------------------------------------------------------------------------

@pytest.mark.unit
def test_registry_builtin_capabilities():
    assert registry.capabilities("chatgpt").supports_tools is True
    assert registry.capabilities("claude_code").supports_tools is False
    assert registry.capabilities("grok_build").supports_tools is False


@pytest.mark.unit
def test_registry_unknown_provider():
    with pytest.raises(ValueError, match="nope"):
        registry.get("nope")
    with pytest.raises(ValueError, match="nope"):
        registry.capabilities("nope")


@pytest.mark.unit
def test_factory_consults_the_registry_for_unknown_providers(fake_provider):
    from tradingagents.llm_clients.factory import create_llm_client

    client = create_llm_client("fakep", "m9", None, effort="low")
    assert client.get_llm().model == "m9"
    with pytest.raises(ValueError, match="Unsupported LLM provider"):
        create_llm_client("definitely-not-a-provider", "m")


@pytest.mark.unit
def test_chatgpt_builtin_delegates_to_upstream_create_llm_client(monkeypatch):
    seen = {}

    def fake_create(provider, model, base_url=None, **kw):
        seen.update(provider=provider, model=model, kw=kw)
        return "client"

    monkeypatch.setattr("tradingagents.llm_clients.factory.create_llm_client", fake_create)
    assert registry.get("chatgpt")(QUICK, effort="low", callbacks=["cb"]) == "client"
    assert seen["provider"] == "chatgpt" and seen["model"] == QUICK
    assert seen["kw"]["reasoning_effort"] == "low" and seen["kw"]["callbacks"] == ["cb"]


@pytest.mark.unit
def test_claude_code_builtin_builds_the_fork_client_with_effort():
    # T1.6: the registry entry is claude_args.create_client, not the plain PR client.
    client = registry.get("claude_code")("opus", effort="high")
    assert type(client).__name__ == "ForkClaudeCodeClient"
    assert client.kwargs["effort"] == "high"


# --- errors --------------------------------------------------------------------------

@pytest.mark.unit
def test_provider_errors_carry_return_code_and_category_only():
    err = ProviderRateLimited(returncode=1)
    assert isinstance(err, ProviderError) and err.returncode == 1
    assert err.category == "rate_limited"
    assert ProviderAuthError(returncode=2).category == "auth"
    assert "rc=1" in str(err)
    assert ProviderError("boom_category").category == "boom_category"


# --- graph wiring --------------------------------------------------------------------

def _capture_setup(monkeypatch):
    from tradingagents.graph import setup

    seen = {}
    for name in ("market_analyst", "sentiment_analyst", "news_analyst", "fundamentals_analyst",
                 "bull_researcher", "bear_researcher", "research_manager", "trader",
                 "aggressive_debator", "neutral_debator", "conservative_debator", "portfolio_manager"):
        def factory(llm, *a, _n=name, **k):
            seen[_n] = llm
            return lambda state: {}
        monkeypatch.setattr(setup, f"create_{name}", factory)
    return setup, seen


def _graph_setup(setup, config=None, **kw):
    from tradingagents.graph.conditional_logic import ConditionalLogic

    return setup.GraphSetup("QUICK", "DEEP", ConditionalLogic(), 3, **({"config": config} if config else {}), **kw)


@pytest.mark.unit
def test_graph_wiring_matches_upstream_tiers_when_fork_is_off(monkeypatch):
    setup, seen = _capture_setup(monkeypatch)
    _graph_setup(setup).setup_graph(("market", "social", "news", "fundamentals"))
    deep = {"research_manager", "portfolio_manager"}
    for role, llm in seen.items():
        assert llm == ("DEEP" if role in deep else "QUICK"), role


@pytest.mark.unit
def test_graph_wiring_uses_role_llms_when_fork_is_on(monkeypatch, fake_provider):
    setup, seen = _capture_setup(monkeypatch)
    every = {r: {"provider": "fakep", "model": f"m-{r}"} for r in roles.ROLES}
    _graph_setup(setup, fork_cfg(**every)).setup_graph(("market", "social", "news", "fundamentals"))
    assert {r: llm.model for r, llm in seen.items()} == {r: f"m-{r}" for r in seen}
    assert set(seen) == set(roles.ROLES) - {"memory_reflection"}


@pytest.mark.unit
@pytest.mark.parametrize("key,role", [("market", "market_analyst"), ("news", "news_analyst"),
                                      ("fundamentals", "fundamentals_analyst")])
def test_graph_construction_rejects_a_tool_role_on_a_cli_provider(monkeypatch, key, role):
    setup, _ = _capture_setup(monkeypatch)
    gs = _graph_setup(setup, fork_cfg(**{role: {"provider": "claude_code", "model": "opus"}}))
    with pytest.raises(RoleCapabilityError, match=role):
        gs.setup_graph((key,))
