"""T1.8: CLI providers and doctor probes never see API-billing env vars (subscriptions only)."""

import json

import pytest

from tradingagents.fork import doctor as d
from tradingagents.fork.providers import claude_args, grok_build

CLAUDE_SCRUBBED = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")
CLAUDE_KEPT = ("CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR", "HOME", "PATH")
SENTINEL = "sk-SENTINEL-value"


class Done:
    returncode = 0
    stdout = json.dumps({"text": "ok", "result": "ok", "loggedIn": True})
    stderr = ""


def capture(monkeypatch, module):
    seen = []

    def fake_run(cmd, **kwargs):
        seen.append(kwargs.get("env"))
        return Done()

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    return seen


@pytest.mark.unit
@pytest.mark.parametrize("value", ["", SENTINEL])
def test_grok_child_env_has_no_xai_key(monkeypatch, value):
    monkeypatch.setenv("XAI_API_KEY", value)
    monkeypatch.setenv("GROK_HOME", "/tmp/grok-home")
    seen = capture(monkeypatch, grok_build)
    grok_build.create_client("grok-4.7", grok_bin="grok").invoke("hi")
    assert seen and all(env is not None for env in seen)
    for env in seen:
        assert "XAI_API_KEY" not in env
        assert env["GROK_HOME"] != "/tmp/grok-home"  # T2.10: fresh per-run dir, auth symlink only
        assert "HOME" in env and "PATH" in env


@pytest.mark.unit
@pytest.mark.parametrize("value", ["", SENTINEL])
@pytest.mark.parametrize("name", CLAUDE_SCRUBBED)
def test_claude_child_env_drops_api_vars_keeps_subscription(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth-keep")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/tmp/claude-cfg")
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    monkeypatch.setenv("CLAUDE_CODE_BIN", "/usr/bin/true")
    from tradingagents.llm_clients import claude_code_client

    seen = capture(monkeypatch, claude_code_client)
    claude_args.create_client("haiku").get_llm().invoke("hi")
    assert seen
    for env in seen:
        for var in CLAUDE_SCRUBBED:
            assert var not in env
        assert "CLAUDECODE" not in env and "CLAUDE_CODE_ENTRYPOINT" not in env
        for var in CLAUDE_KEPT:
            assert var in env


@pytest.mark.unit
def test_scrub_helpers_do_not_mutate_input():
    base = {"XAI_API_KEY": "", "ANTHROPIC_API_KEY": "", "HOME": "/h"}
    grok_build.scrub_env(base)
    claude_args.scrub_env(base)
    assert set(base) == {"XAI_API_KEY", "ANTHROPIC_API_KEY", "HOME"}


@pytest.mark.unit
@pytest.mark.parametrize("value", ["", SENTINEL])
def test_scrubbed_env_single_entry_point(value):
    base = dict.fromkeys((*CLAUDE_SCRUBBED, "XAI_API_KEY", "OPENAI_API_KEY"), value)
    base.update(HOME="/h", PATH="/bin", CLAUDE_CODE_OAUTH_TOKEN="t")
    claude = d.scrubbed_env("claude", base)
    grok = d.scrubbed_env("grok", base)
    assert not set(CLAUDE_SCRUBBED) & set(claude) and "XAI_API_KEY" not in grok
    assert claude["CLAUDE_CODE_OAUTH_TOKEN"] == "t" and grok["HOME"] == "/h"
    with pytest.raises(ValueError):
        d.scrubbed_env("other", base)


@pytest.mark.unit
def test_doctor_probes_run_with_scrubbed_env(monkeypatch):
    for var in (*CLAUDE_SCRUBBED, "XAI_API_KEY"):
        monkeypatch.setenv(var, "")
    seen = []

    def fake_run(cmd, **kwargs):
        seen.append((cmd[0], kwargs.get("env")))
        return Done()

    monkeypatch.setattr(d.subprocess, "run", fake_run)
    d.probe_claude(which=lambda n: f"/usr/bin/{n}")
    d.probe_grok(which=lambda n: f"/usr/bin/{n}", environ={"GROK_HOME": "/nonexistent"})
    assert len(seen) >= 4   # the grok live path is now the registry client (scrubbed in test_grok_build)
    for binary, env in seen:
        assert env is not None
        banned = set(CLAUDE_SCRUBBED) if binary.endswith("claude") else {"XAI_API_KEY"}
        assert not banned & set(env)


@pytest.mark.unit
@pytest.mark.parametrize("value", ["", SENTINEL])
def test_doctor_warns_names_only(value):
    env = {"XAI_API_KEY": value, "OPENAI_API_KEY": value, "ANTHROPIC_BASE_URL": value, "HOME": "/h"}
    report = d.collect(
        runner=lambda argv, timeout: (0, "", ""), which=lambda n: None, environ=env,
        chatgpt=lambda: d.Status(logged_in=True),
    )
    assert report["warnings"] == [{
        "category": "api_key_in_environment",
        "names": ["XAI_API_KEY", "ANTHROPIC_BASE_URL", "OPENAI_API_KEY"],
    }]
    text = d.render(report) + json.dumps(report)
    assert "api_key_in_environment" in text
    if value:
        assert value not in text


@pytest.mark.unit
def test_doctor_no_warning_when_clean_and_warning_keeps_ok():
    def runner(argv, timeout):
        if argv[-1] == "--version":
            return 0, (d.TESTED_CLAUDE_VERSION if argv[0].endswith("claude") else d.TESTED_GROK_VERSION), ""
        if argv[1:] == ["models"]:
            return 0, "", "You are logged in with grok.com."
        return 0, json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"}), ""

    kw = {"runner": runner, "which": lambda n: f"/usr/bin/{n}",
          "chatgpt": lambda: d.Status(logged_in=True)}
    clean = d.collect(environ={"GROK_HOME": "/nonexistent"}, **kw)
    assert clean["warnings"] == [] and clean["ok"] is True
    warned = d.collect(environ={"GROK_HOME": "/nonexistent", "ANTHROPIC_API_KEY": ""}, **kw)
    assert warned["warnings"] and warned["ok"] is True


@pytest.mark.unit
def test_live_chatgpt_uses_default_role_map_quick_model(monkeypatch):
    from tradingagents.fork import roles
    from tradingagents.fork.providers import registry

    used = []

    class Client:
        def get_llm(self):
            return type("L", (), {"invoke": lambda self, p: None})()

    monkeypatch.setattr(registry, "create_registered_client",
                        lambda provider, model: used.append((provider, model)) or Client())
    d.live_checks({"chatgpt": d.Status(logged_in=True)}, runner=lambda a, t: (0, "", ""),
                  calls={"claude": lambda: None})
    assert used == [("chatgpt", roles.CHATGPT_QUICK)] and roles.CHATGPT_QUICK != "gpt-5-mini"
