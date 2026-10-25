"""T1.12: CLI provider hardening (spawn errors, retries, XAI_* scrub, error chains, grok config)."""

import json
import subprocess

import pytest
from langchain_core.messages import HumanMessage
from pydantic import BaseModel

import tradingagents.llm_clients.claude_code_client as cc
from tradingagents.fork.errors import ProviderAuthError, ProviderError
from tradingagents.fork.providers import claude_args, grok_build

LEAKS = ("bob.leak@example.com", "sk-ant-LEAKTOKEN123", "xai-LEAKTOKEN456")
LEAKY_TEXT = " ".join(LEAKS)


def _claude_llm(monkeypatch, **kw):
    monkeypatch.setenv("CLAUDE_CODE_BIN", "claude")
    return claude_args.create_client("sonnet", **kw).get_llm()


def _grok_llm(**kw):
    return grok_build.create_client("m", grok_bin="grok", **kw)


def _chain_text(exc):
    """Every string reachable from the exception and its __cause__/__context__ chain."""
    seen, out, stack = set(), [], [exc]
    while stack:
        e = stack.pop()
        if e is None or id(e) in seen:
            continue
        seen.add(id(e))
        out += [str(e), repr(e), repr(e.args), repr(getattr(e, "__dict__", {}))]
        out.append(getattr(e, "doc", "") or "")  # JSONDecodeError keeps the whole document
        stack += [e.__cause__, e.__context__]
    return "\n".join(out)


def _assert_clean(exc):
    text = _chain_text(exc)
    for leak in LEAKS:
        assert leak not in text
    assert exc.__cause__ is None and exc.__context__ is None


# --- claude spawn errors / retries -------------------------------------------------------


@pytest.mark.unit
def test_claude_file_not_found_is_not_installed(monkeypatch):
    def boom(*a, **k):
        raise FileNotFoundError(2, "No such file", "claude")

    monkeypatch.setattr(cc.subprocess, "run", boom)
    with pytest.raises(ProviderAuthError) as err:
        _claude_llm(monkeypatch).invoke("x")
    assert err.value.category == "not_installed"


@pytest.mark.unit
@pytest.mark.parametrize("exc", [OSError(7, "Argument list too long"), PermissionError(13, "denied")])
def test_claude_other_oserror_is_spawn_failed(monkeypatch, exc):
    def boom(*a, **k):
        raise exc

    monkeypatch.setattr(cc.subprocess, "run", boom)
    with pytest.raises(ProviderError) as err:
        _claude_llm(monkeypatch).invoke("x")
    assert type(err.value) is ProviderError  # not Auth/RateLimited: no fallback
    assert err.value.category == "spawn_failed"


@pytest.mark.unit
def test_claude_max_retries_kwarg_cannot_change_zero(monkeypatch):
    assert _claude_llm(monkeypatch, max_retries=5).max_retries == 0
    assert _claude_llm(monkeypatch).max_retries == 0


# --- grok env ----------------------------------------------------------------------------


@pytest.mark.unit
def test_grok_scrub_env_drops_every_xai_var():
    base = {"XAI_API_KEY": "", "XAI_BASE_URL": "u", "XAI_ANYTHING": "z", "HOME": "/h", "GROK_HOME": "/g"}
    assert grok_build.scrub_env(base) == {"HOME": "/h", "GROK_HOME": "/g"}


# --- error chains carry no raw CLI output -------------------------------------------------


class _Done:
    def __init__(self, rc=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = rc, stdout, stderr


class Schema(BaseModel):
    rating: str


def _claude_run(monkeypatch, done):
    monkeypatch.setattr(cc.subprocess, "run", lambda *a, **k: done)


@pytest.mark.unit
@pytest.mark.parametrize(
    "done",
    [
        _Done(1, stdout=json.dumps({"is_error": True, "result": f"rate limit {LEAKY_TEXT}"})),
        _Done(1, stdout=json.dumps({"is_error": True, "result": f"not logged in {LEAKY_TEXT}"})),
        _Done(1, stdout=json.dumps({"is_error": True, "result": f"boom {LEAKY_TEXT}"})),
        _Done(2, stdout=f"not json {LEAKY_TEXT}", stderr=f"err {LEAKY_TEXT}"),
    ],
)
def test_claude_errors_have_clean_chain(monkeypatch, done):
    _claude_run(monkeypatch, done)
    with pytest.raises(ProviderError) as err:
        _claude_llm(monkeypatch).invoke([HumanMessage(content="x")])
    _assert_clean(err.value)


@pytest.mark.unit
def test_claude_timeout_and_spawn_chain_clean(monkeypatch):
    def timeout(*a, **k):
        raise subprocess.TimeoutExpired(cmd=["claude", LEAKY_TEXT], timeout=1)

    def spawn(*a, **k):
        raise OSError(7, LEAKY_TEXT)

    for fn in (timeout, spawn):
        monkeypatch.setattr(cc.subprocess, "run", fn)
        with pytest.raises(ProviderError) as err:
            _claude_llm(monkeypatch).invoke("x")
        _assert_clean(err.value)


def _grok_run(monkeypatch, done=None, exc=None):
    def fake(*a, **k):
        if exc:
            raise exc
        return done

    monkeypatch.setattr(grok_build.subprocess, "run", fake)


@pytest.mark.unit
@pytest.mark.parametrize(
    "done",
    [
        _Done(1, stderr=f"rate limit {LEAKY_TEXT}"),
        _Done(1, stderr=f"please log in {LEAKY_TEXT}"),
        _Done(3, stderr=f"weird {LEAKY_TEXT}", stdout=LEAKY_TEXT),
        _Done(0, stdout=f"not json {LEAKY_TEXT}"),
        _Done(0, stdout=json.dumps([LEAKY_TEXT])),
        _Done(0, stdout=json.dumps({"error": f"boom {LEAKY_TEXT}"})),
        _Done(0, stderr=f"tool names no tool {LEAKY_TEXT}", stdout="{}"),
    ],
)
def test_grok_errors_have_clean_chain(monkeypatch, done):
    _grok_run(monkeypatch, done)
    with pytest.raises(ProviderError) as err:
        _grok_llm().invoke("x")
    _assert_clean(err.value)


@pytest.mark.unit
def test_grok_spawn_and_timeout_chain_clean(monkeypatch):
    excs = [
        subprocess.TimeoutExpired(cmd=["grok", LEAKY_TEXT], timeout=1),
        FileNotFoundError(2, LEAKY_TEXT),
        OSError(7, LEAKY_TEXT),
    ]
    for exc in excs:
        _grok_run(monkeypatch, exc=exc)
        with pytest.raises(ProviderError) as err:
            _grok_llm().invoke("x")
        _assert_clean(err.value)


@pytest.mark.unit
def test_grok_invalid_structured_output_chain_clean(monkeypatch):
    reply = {"structured_output": {"rating": ["not", LEAKY_TEXT]}}
    _grok_run(monkeypatch, _Done(0, stdout=json.dumps(reply)))
    with pytest.raises(ProviderError) as err:
        _grok_llm().with_structured_output(Schema).invoke("x")
    assert err.value.category == "invalid_output"
    _assert_clean(err.value)


# --- grok user-level config isolation -----------------------------------------------------

SWITCHES = {
    "GROK_MEMORY": "0",
    "GROK_CLAUDE_AGENTS_ENABLED": "0",
    "GROK_CLAUDE_HOOKS_ENABLED": "0",
    "GROK_CLAUDE_MCPS_ENABLED": "0",
    "GROK_CLAUDE_RULES_ENABLED": "0",
    "GROK_CLAUDE_SKILLS_ENABLED": "0",
    "GROK_CURSOR_AGENTS_ENABLED": "0",
    "GROK_CURSOR_HOOKS_ENABLED": "0",
    "GROK_CURSOR_MCPS_ENABLED": "0",
    "GROK_CURSOR_RULES_ENABLED": "0",
    "GROK_CURSOR_SKILLS_ENABLED": "0",
}


@pytest.mark.unit
def test_grok_child_env_disables_foreign_config_keeps_login(monkeypatch):
    monkeypatch.setenv("GROK_HOME", "/tmp/grok-home")
    monkeypatch.setenv("XAI_API_KEY", "x")
    monkeypatch.setenv("GROK_MEMORY", "1")  # parent value must not win
    seen = []

    def fake(cmd, **kwargs):
        seen.append(kwargs["env"])
        return _Done(0, stdout=json.dumps({"text": "ok"}))

    monkeypatch.setattr(grok_build.subprocess, "run", fake)
    _grok_llm().invoke("x")
    env = seen[0]
    for name, value in SWITCHES.items():
        assert env[name] == value
    # T2.10: GROK_HOME is a fresh per-run dir (auth.json symlink only), not the real one
    assert env["GROK_HOME"] != "/tmp/grok-home" and env["GROK_HOME"] == env["HOME"] + "/.grok"
    assert "XAI_API_KEY" not in env
    assert "HOME" in env and "PATH" in env
