"""T1.4: grok_build provider (text + JSON schema, no tools), against the fake grok CLI."""

import json
import os
import shutil
import time

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from pydantic import BaseModel

from tradingagents.fork.errors import ProviderAuthError, ProviderError, ProviderRateLimited
from tradingagents.fork.providers import grok_build, registry
from tradingagents.fork.providers.grok_build import ChatGrokBuild, create_client, render_prompt

LEAKS = ("leaky.person", "example.com", "SECRETTOKEN", "xai-", "panic", "boom")


class Verdict(BaseModel):
    rating: str
    summary: str


@pytest.fixture
def fake(monkeypatch, tmp_path):
    """Select a grok fixture; returns a function giving the logged calls."""
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_CLI_LOG", str(log))

    def use(script="grok_default"):
        monkeypatch.setenv("FAKE_CLI_SCRIPT", script)

    use()

    def calls():
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    use.calls = calls
    return use


def llm(**kw):
    return create_client("grok-4.7", **kw)


# --- invoke ----------------------------------------------------------------------------

@pytest.mark.unit
def test_invoke_returns_text(fake):
    out = llm().invoke("hello")
    assert isinstance(out, AIMessage)
    assert out.content == "canned grok reply"


@pytest.mark.unit
def test_exact_argv_and_empty_cwd(fake):
    llm().invoke("hello")
    (call,) = fake.calls()
    argv = call["argv"]
    assert argv[0] == "--prompt-file" and argv[1].endswith("prompt.txt")
    assert argv[2:] == ["--output-format", "json", "--tools", "", "-m", "grok-4.7"]
    assert "hello" not in " ".join(argv)  # prompt never in argv
    assert call["prompt_file"] == "[User]\nhello"
    assert not os.path.exists(argv[1])  # deleted afterwards
    assert not os.path.exists(call["cwd"])  # fresh temp cwd, removed afterwards
    assert os.path.realpath(call["cwd"]) != os.path.realpath(os.getcwd())


@pytest.mark.unit
def test_effort_and_schema_flags(fake):
    llm(effort="high").with_structured_output(Verdict).invoke("x")
    argv = fake.calls()[0]["argv"]
    assert argv[argv.index("--effort") + 1] == "high"
    assert json.loads(argv[argv.index("--json-schema") + 1])["required"] == ["rating", "summary"]
    assert argv[argv.index("--tools") + 1] == ""


@pytest.mark.unit
def test_system_prompt_override_is_opt_in_and_never_carries_the_prompt(fake):
    model = create_client("grok-4.7", override_system=True)
    model.invoke([SystemMessage(content="ROLE TEXT"), HumanMessage(content="q")])
    call = fake.calls()[0]
    argv = call["argv"]
    assert argv[argv.index("--system-prompt-override") + 1] == grok_build.GENERIC_SYSTEM
    assert "ROLE TEXT" not in " ".join(argv)
    assert "ROLE TEXT" in call["prompt_file"]


@pytest.mark.unit
@pytest.mark.parametrize("override", [False, True])
def test_never_unsafe_flags(fake, override):
    create_client("grok-4.7", effort="low", override_system=override).with_structured_output(
        Verdict
    ).invoke("x")
    argv = fake.calls()[0]["argv"]
    for bad in ("--always-approve", "--yolo", "--permission-mode", "--allow", "-p", "--single",
                "--disallowed-tools", "--sandbox"):
        assert bad not in argv
    assert argv.count("--tools") == 1


@pytest.mark.unit
def test_timeout_configurable_default_180(fake, monkeypatch):
    assert llm().timeout == 180
    assert create_client("m", timeout=7).timeout == 7
    seen = {}
    real = grok_build.subprocess.run

    def spy(*a, **k):
        seen.update(k)
        return real(*a, **k)

    monkeypatch.setattr(grok_build.subprocess, "run", spy)
    create_client("m", timeout=9).invoke("x")
    assert seen["timeout"] == 9


@pytest.mark.unit
def test_timeout_raises_provider_error(fake, monkeypatch):
    def boom(*a, **k):
        raise grok_build.subprocess.TimeoutExpired(cmd="grok", timeout=1)

    monkeypatch.setattr(grok_build.subprocess, "run", boom)
    with pytest.raises(ProviderError) as err:
        llm().invoke("x")
    assert err.value.category == "timeout"


@pytest.mark.unit
def test_missing_binary_is_provider_error(fake):
    with pytest.raises(ProviderError) as err:
        create_client("m", grok_bin="/nonexistent/grok-xyz").invoke("x")
    assert err.value.category == "not_installed"


# --- prompt rendering ------------------------------------------------------------------

@pytest.mark.unit
def test_render_prompt_snapshot():
    messages = [
        SystemMessage(content="You are the sentiment analyst."),
        HumanMessage(content="Score NVDA."),
        AIMessage(content="Which window?"),
        HumanMessage(content=[{"type": "text", "text": "Last 24h."}]),
    ]
    expected = (
        "[System]\nYou are the sentiment analyst.\n\n"
        "[User]\nScore NVDA.\n\n"
        "[Assistant]\nWhich window?\n\n"
        "[User]\nLast 24h."
    )
    assert render_prompt(messages) == expected
    assert render_prompt(messages) == render_prompt(list(messages))  # deterministic


@pytest.mark.unit
def test_system_messages_hoisted_first():
    out = render_prompt([HumanMessage(content="a"), SystemMessage(content="s")])
    assert out == "[System]\ns\n\n[User]\na"


# --- structured output -----------------------------------------------------------------

@pytest.mark.unit
def test_structured_output_from_json_text(fake):
    out = llm().with_structured_output(Verdict).invoke("x")  # fake puts JSON in text
    assert out == Verdict(rating="Buy", summary="canned structured grok output")


@pytest.mark.unit
def test_structured_output_prefers_structured_field(fake):
    fake("grok_structured_field")
    assert llm().with_structured_output(Verdict).invoke("x").rating == "Sell"


@pytest.mark.unit
def test_structured_output_json_in_fenced_text(fake):
    fake("grok_fenced_json")
    assert llm().with_structured_output(Verdict).invoke("x").rating == "Hold"


@pytest.mark.unit
def test_structured_output_dict_schema(fake):
    schema = Verdict.model_json_schema()
    out = llm().with_structured_output(schema).invoke("x")
    assert out == {"rating": "Buy", "summary": "canned structured grok output"}


@pytest.mark.unit
def test_structured_output_invalid_text_raises_provider_error(fake):
    fake("grok_not_json")
    with pytest.raises(ProviderError) as err:
        llm().with_structured_output(Verdict).invoke("x")
    assert err.value.category == "invalid_output"
    assert "not json" not in str(err.value) + repr(err.value)


@pytest.mark.unit
def test_structured_output_schema_mismatch_raises_provider_error(fake):
    class Other(BaseModel):
        needed: int

    with pytest.raises(ProviderError) as err:
        llm().with_structured_output(Other).invoke("x")
    assert err.value.category == "invalid_output"


@pytest.mark.unit
def test_structured_output_accepts_chat_prompt_value(fake):
    from langchain_core.prompts import ChatPromptTemplate

    chain = ChatPromptTemplate.from_messages([("system", "S"), ("human", "{q}")]) | (
        llm().with_structured_output(Verdict)
    )
    assert chain.invoke({"q": "hi"}).rating == "Buy"
    assert fake.calls()[0]["prompt_file"] == "[System]\nS\n\n[User]\nhi"


# --- no tools --------------------------------------------------------------------------

@pytest.mark.unit
def test_bind_tools_not_supported():
    with pytest.raises(NotImplementedError, match="grok_build has no tool calling; map tool roles"):
        llm().bind_tools([])


# --- errors ----------------------------------------------------------------------------

@pytest.mark.unit
def test_names_no_tool_stderr_fails_closed(fake):
    fake("grok_names_no_tool")
    with pytest.raises(ProviderError) as err:
        llm().invoke("x")
    assert type(err.value) is ProviderError
    assert err.value.category == "tools_unverified"
    assert err.value.returncode == 0


@pytest.mark.unit
@pytest.mark.parametrize(
    "script,exc,category,rc",
    [
        ("grok_not_logged_in", ProviderAuthError, "auth", 1),
        ("grok_rate_limit", ProviderRateLimited, "rate_limited", 1),
        ("grok_auth_leaky", ProviderAuthError, "auth", 1),
        ("grok_rate_leaky", ProviderRateLimited, "rate_limited", 1),
        ("grok_crash", ProviderError, "cli_error", 2),
    ],
)
def test_cli_failures_are_typed_and_leak_nothing(fake, script, exc, category, rc):
    fake(script)
    for call in (
        lambda: llm().invoke("x"),
        lambda: llm().with_structured_output(Verdict).invoke("x"),
    ):
        with pytest.raises(ProviderError) as err:
            call()
        assert type(err.value) is exc
        assert (err.value.category, err.value.returncode) == (category, rc)
        text = str(err.value) + repr(err.value) + repr(err.value.args)
        for needle in LEAKS:
            assert needle not in text


@pytest.mark.unit
def test_error_context_does_not_hold_raw_output(fake):
    fake("grok_auth_leaky")
    with pytest.raises(ProviderError) as err:
        llm().invoke("x")
    chain, e = [], err.value
    while e is not None:
        chain.append(str(e) + repr(e))
        e = e.__cause__ or e.__context__
    assert not any(n in "".join(chain) for n in LEAKS)


@pytest.mark.unit
def test_non_json_stdout_is_bad_output(fake, monkeypatch):
    class Done:
        returncode, stderr, stdout = 0, "", "<html>leaky.person@example.com</html>"

    monkeypatch.setattr(grok_build.subprocess, "run", lambda *a, **k: Done())
    with pytest.raises(ProviderError) as err:
        llm().invoke("x")
    assert err.value.category == "bad_output"
    assert "leaky" not in str(err.value) + repr(err.value)


# --- usage -----------------------------------------------------------------------------

@pytest.mark.unit
def test_usage_exposed_on_message(fake):
    out = llm().invoke("x")
    usage = out.response_metadata["usage"]
    assert usage == {
        "input_tokens": 100,
        "output_tokens": 30,
        "reasoning_tokens": 5,
        "total_tokens": 135,
        "cache_read_input_tokens": 20,
        "cache_creation_input_tokens": 0,
    }
    assert tuple(usage) == grok_build.USAGE_KEYS
    meta = out.usage_metadata
    assert (meta["input_tokens"], meta["output_tokens"], meta["total_tokens"]) == (120, 30, 135)
    assert meta["input_token_details"]["cache_read"] == 20
    assert meta["output_token_details"]["reasoning"] == 5
    assert out.response_metadata["cost_usd"] == 0.004


@pytest.mark.unit
def test_missing_usage_defaults_to_zeros(monkeypatch):
    class Done:
        returncode, stderr, stdout = 0, "", json.dumps({"text": "hi"})

    monkeypatch.setattr(grok_build.subprocess, "run", lambda *a, **k: Done())
    out = llm().invoke("x")
    assert out.response_metadata["usage"] == dict.fromkeys(grok_build.USAGE_KEYS, 0)
    assert out.usage_metadata["total_tokens"] == 0


# --- registry --------------------------------------------------------------------------

@pytest.mark.unit
def test_registry_builds_the_real_provider(fake):
    built = registry.get("grok_build")("grok-4.6", effort="medium", base_url=None, timeout=11)
    assert isinstance(built, ChatGrokBuild)
    assert (built.model, built.effort, built.timeout) == ("grok-4.6", "medium", 11)
    assert registry.capabilities("grok_build").supports_tools is False
    assert registry.create_registered_client("grok_build", "grok-4.7").invoke("x").content


@pytest.mark.unit
def test_create_client_resolves_binary_from_path():
    assert create_client("m").grok_bin == shutil.which("grok")


# --- live ------------------------------------------------------------------------------

@pytest.mark.integration
def test_live_plain_and_schema_call():
    """Two real grok calls (cheap, tools off). Prints wall ms and input tokens."""
    model = create_client("grok-4.7", override_system=os.environ.get("GROK_LIVE_OVERRIDE") == "1")
    started = time.monotonic()
    out = model.invoke([SystemMessage(content="Reply tersely."), HumanMessage(content="Say pong.")])
    plain_ms = int((time.monotonic() - started) * 1000)
    assert "pong" in out.content.lower()
    usage = out.response_metadata["usage"]
    assert usage["output_tokens"] > 0

    class Pong(BaseModel):
        word: str

    started = time.monotonic()
    got = model.with_structured_output(Pong).invoke("Return JSON with word set to pong.")
    schema_ms = int((time.monotonic() - started) * 1000)
    assert got.word.lower() == "pong"
    print(f"LIVE plain_ms={plain_ms} schema_ms={schema_ms} usage={usage}")
