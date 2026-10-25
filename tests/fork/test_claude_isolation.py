"""T1.3: claude_code isolation argv, env scrub and typed error mapping."""

import json
import os
import subprocess

import pytest
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel

from tradingagents.fork.errors import ProviderAuthError, ProviderError, ProviderRateLimited
from tradingagents.fork.providers import claude_args
from tradingagents.llm_clients.claude_code_client import ChatClaudeCode

_ORIG_CONFIG_DIR = os.environ.get("CLAUDE_CONFIG_DIR")  # before the sandbox rewrites it
MSGS = [SystemMessage(content="You are the trader."), HumanMessage(content="Buy or sell?")]


class Rating(BaseModel):
    rating: str
    summary: str


@pytest.fixture
def cli_log(tmp_path, monkeypatch):
    log = tmp_path / "log.jsonl"
    monkeypatch.setenv("FAKE_CLI_LOG", str(log))
    return lambda: [json.loads(x) for x in log.read_text().splitlines()]


def _flag(argv, name):
    return argv[argv.index(name) + 1]


def _llm(**kw):
    return claude_args.create_client("sonnet", **kw).get_llm()


# --- seam ------------------------------------------------------------------------------


def test_seam_defaults_keep_pr_behaviour(monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen.update(cmd=cmd, kwargs=kwargs)
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"result": "x"}), stderr="")

    import tradingagents.llm_clients.claude_code_client as cc

    monkeypatch.setattr(cc.subprocess, "run", fake_run)
    llm = ChatClaudeCode(claude_bin="claude")
    assert llm.extra_args == [] and llm.env is None
    llm.invoke(MSGS)
    assert seen["kwargs"]["env"] is None  # None = inherit, same as no env kwarg
    assert seen["cmd"][-2:] == ["--system-prompt", "You are the trader."]


# --- argv --------------------------------------------------------------------------------


def test_plain_argv_exact(cli_log):
    _llm(effort="high").invoke(MSGS)
    (entry,) = cli_log()
    assert entry["argv"] == [
        "-p", "--model", "sonnet", "--output-format", "json", "--tools", "",
        "--strict-mcp-config", "--setting-sources", "", "--no-session-persistence",
        "--system-prompt", "You are the trader.", "--effort", "high",
        "--disable-slash-commands", "--exclude-dynamic-system-prompt-sections",
    ]
    assert entry["stdin"] == "[User]\nBuy or sell?"


def test_no_effort_flag_when_unset(cli_log):
    _llm().invoke(MSGS)
    assert "--effort" not in cli_log()[0]["argv"]


def test_json_schema_argv(cli_log):
    out = _llm().with_structured_output(Rating).invoke(MSGS)
    assert out.rating == "Hold"
    argv = cli_log()[0]["argv"]
    assert json.loads(_flag(argv, "--json-schema"))["properties"]["rating"]
    for flag, val in [("--tools", ""), ("--setting-sources", ""), ("--output-format", "json")]:
        assert _flag(argv, flag) == val
    for flag in ("-p", "--strict-mcp-config", "--disable-slash-commands",
                 "--exclude-dynamic-system-prompt-sections", "--no-session-persistence"):
        assert flag in argv


def test_cwd_is_fresh_temp_dir_and_prompt_via_stdin(monkeypatch):
    import tradingagents.llm_clients.claude_code_client as cc

    seen = []

    def fake_run(cmd, **kwargs):
        seen.append(kwargs)
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"result": "x"}), stderr="")

    monkeypatch.setattr(cc.subprocess, "run", fake_run)
    llm = _llm()
    llm.invoke(MSGS)
    llm.invoke(MSGS)
    assert seen[0]["input"] == "[User]\nBuy or sell?"
    assert "ta-claude-" in seen[0]["cwd"]
    assert seen[0]["cwd"] != seen[1]["cwd"]


# --- env scrub ---------------------------------------------------------------------------


def test_scrub_drops_session_vars_keeps_credentials():
    base = {
        "HOME": "/h", "PATH": "/p", "CLAUDE_CONFIG_DIR": "/c", "CLAUDE_CODE_OAUTH_TOKEN": "tok",
        "CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDE_CODE_SSE_PORT": "1234",
        "CLAUDE_CODE_SOMETHING_ELSE": "x", "OTHER": "kept",
    }
    out = claude_args.scrub_env(base)
    assert out == {
        "HOME": "/h", "PATH": "/p", "CLAUDE_CONFIG_DIR": "/c", "CLAUDE_CODE_OAUTH_TOKEN": "tok",
        "OTHER": "kept",
    }
    assert base["CLAUDECODE"] == "1"  # input untouched


def test_child_env_is_scrubbed_end_to_end(monkeypatch):
    import tradingagents.llm_clients.claude_code_client as cc

    for k, v in {"CLAUDECODE": "1", "CLAUDE_CODE_SSE_PORT": "9", "CLAUDE_CODE_OAUTH_TOKEN": "t"}.items():
        monkeypatch.setenv(k, v)
    seen = {}

    def fake_run(cmd, **kwargs):
        seen.update(kwargs["env"])
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"result": "x"}), stderr="")

    monkeypatch.setattr(cc.subprocess, "run", fake_run)
    _llm().invoke(MSGS)
    assert "CLAUDECODE" not in seen and "CLAUDE_CODE_SSE_PORT" not in seen
    assert seen["CLAUDE_CODE_OAUTH_TOKEN"] == "t" and "PATH" in seen and "HOME" in seen


# --- error mapping -------------------------------------------------------------------------


def test_rate_limit_maps(monkeypatch):
    monkeypatch.setenv("FAKE_CLI_SCRIPT", "claude_rate_limit")
    with pytest.raises(ProviderRateLimited) as ei:
        _llm().invoke(MSGS)
    assert ei.value.category == "rate_limited"
    assert "reset at" not in str(ei.value)


def test_not_logged_in_maps(monkeypatch):
    monkeypatch.setenv("FAKE_CLI_SCRIPT", "claude_not_logged_in")
    with pytest.raises(ProviderAuthError) as ei:
        _llm().invoke(MSGS)
    assert "Not logged in" not in str(ei.value)


def test_missing_binary_maps(monkeypatch):
    llm = _llm().model_copy(update={"claude_bin": "/nonexistent/missing-cli"})
    with pytest.raises(ProviderAuthError, match="claude CLI not found"):
        llm.invoke(MSGS)
    monkeypatch.setenv("CLAUDE_CODE_BIN", "")
    monkeypatch.setenv("PATH", "/nonexistent")
    with pytest.raises(ProviderAuthError, match="claude CLI not found"):
        claude_args.create_client("sonnet").get_llm()


def test_unknown_failure_is_provider_error_with_rc():
    llm = _llm()

    def boom(self, system, prompt, schema):
        raise RuntimeError("claude -p gave no JSON (exit 3): weird")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(ChatClaudeCode, "_run", boom)
        with pytest.raises(ProviderError) as ei:
            llm.invoke(MSGS)
    assert type(ei.value) is ProviderError and ei.value.returncode == 3
    assert "weird" not in str(ei.value)


def test_timeout_maps_to_provider_error(monkeypatch):
    import tradingagents.llm_clients.claude_code_client as cc

    def fake_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, 1)

    monkeypatch.setattr(cc.subprocess, "run", fake_run)
    with pytest.raises(ProviderError) as ei:
        _llm().invoke(MSGS)
    assert ei.value.category == "timeout"


@pytest.mark.parametrize(
    "result,exc",
    [
        ("429 Too Many Requests user=bob@example.com sk-ant-oat01-SECRETSECRET", ProviderRateLimited),
        ("Invalid credentials for bob@example.com token sk-ant-oat01-SECRETSECRET", ProviderAuthError),
        ("something odd bob@example.com sk-ant-oat01-SECRETSECRET", ProviderError),
    ],
)
def test_no_raw_text_in_exception(monkeypatch, tmp_path, result, exc):
    fixture = tmp_path / "f.json"
    fixture.write_text(json.dumps({"result": result, "is_error": True, "_fake": {"exit_code": 1}}))
    monkeypatch.setenv("FAKE_CLI_SCRIPT", str(fixture))
    with pytest.raises(exc) as ei:
        _llm().invoke(MSGS)
    shown = str(ei.value) + repr(ei.value) + repr(ei.value.args)
    assert "bob@example.com" not in shown and "SECRETSECRET" not in shown
    assert type(ei.value) is exc


def test_stderr_tail_not_leaked(monkeypatch, tmp_path):
    fixture = tmp_path / "f.json"
    fixture.write_text(json.dumps({"_fake": {"stdout": False, "stderr": "boom bob@example.com", "exit_code": 2}}))
    monkeypatch.setenv("FAKE_CLI_SCRIPT", str(fixture))
    with pytest.raises(ProviderError) as ei:
        _llm().invoke(MSGS)
    assert "bob@example.com" not in str(ei.value) + repr(ei.value)
    assert ei.value.returncode == 2


# --- live ----------------------------------------------------------------------------------


@pytest.mark.integration
def test_live_haiku_cache_creation_small(monkeypatch):
    import shutil

    # conftest injects placeholder API keys, which the CLI would prefer over the login.
    for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    # The sandbox fixture points CLAUDE_CONFIG_DIR at an empty dir; restore the real one.
    if _ORIG_CONFIG_DIR is None:
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    else:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", _ORIG_CONFIG_DIR)

    claude = os.environ.get("CLAUDE_CODE_BIN") or shutil.which("claude")
    assert claude
    llm = claude_args.create_client("haiku").get_llm().model_copy(update={"claude_bin": claude})
    done = {}
    import tradingagents.llm_clients.claude_code_client as cc

    real = cc._log_usage

    def capture(model, reply):
        done.update(reply)
        real(model, reply)

    cc._log_usage = capture
    try:
        out = llm.invoke([SystemMessage(content="Reply with one word."), HumanMessage(content="Say ok")])
    finally:
        cc._log_usage = real
    assert out.content
    usage = done["usage"]
    print("LIVE usage:", usage, "cost:", done.get("total_cost_usd"))
    assert usage["cache_creation_input_tokens"] <= 2000
