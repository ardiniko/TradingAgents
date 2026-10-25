"""T2.6: grok doctor probes use the app's isolated env; fork ChatGPT client pins SDK retries to 0."""

from tradingagents.fork import doctor
from tradingagents.fork.providers import registry
from tradingagents.llm_clients import factory


def test_grok_probe_env_is_isolated_and_scrubbed():
    env = doctor.scrubbed_env("grok", {"PATH": "/bin", "XAI_API_KEY": "k", "XAI_BASE": "u"})
    assert env["GROK_MEMORY"] == "0"
    for vendor in ("CLAUDE", "CURSOR"):
        for kind in ("AGENTS", "HOOKS", "MCPS", "RULES", "SKILLS"):
            assert env[f"GROK_{vendor}_{kind}_ENABLED"] == "0"
    assert not [k for k in env if k.startswith("XAI_")]
    assert env["PATH"] == "/bin"


def test_claude_probe_env_unchanged_by_grok_isolation():
    env = doctor.scrubbed_env("claude", {"PATH": "/bin", "ANTHROPIC_API_KEY": "k"})
    assert "ANTHROPIC_API_KEY" not in env
    assert "GROK_MEMORY" not in env


def test_fork_chatgpt_client_pins_sdk_retries_to_zero(monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_LLM_MAX_RETRIES", "5")
    client = registry.create_registered_client("chatgpt", "gpt-5", max_retries=5)
    assert client.kwargs["max_retries"] == 0
    assert registry.get("chatgpt")("gpt-5", effort="low").kwargs["max_retries"] == 0


def test_upstream_retry_setting_untouched_when_fork_off():
    kwargs = factory.build_llm_kwargs({"llm_provider": "chatgpt", "llm_max_retries": 4})
    assert kwargs["max_retries"] == 4
    assert "max_retries" not in factory.build_llm_kwargs({"llm_provider": "chatgpt"})
    upstream = factory.create_llm_client("chatgpt", "gpt-5", None, **kwargs)
    assert upstream.kwargs["max_retries"] == 4
    assert "max_retries" not in factory.create_llm_client("chatgpt", "gpt-5").kwargs
