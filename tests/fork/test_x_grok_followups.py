"""T2.7: public grok_build helpers, usage on every fetch, provider_capacity mapping (fakes only)."""

import ast
import json
import subprocess
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from tradingagents.fork.doctor import TESTED_GROK_VERSION
from tradingagents.fork.errors import ProviderError
from tradingagents.fork.providers import grok_build
from tradingagents.fork.sentiment import fetch_x_sentiment, x_grok

NOW = datetime(2026, 10, 25, 12, 0, tzinfo=UTC)
TODAY = date.today().isoformat()


@pytest.fixture
def fake(monkeypatch, tmp_path):
    """Select a grok stream fixture; ``fake.calls()`` gives the logged non-version calls."""
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_CLI_LOG", str(log))
    monkeypatch.setenv("FAKE_CLI_VERSION", TESTED_GROK_VERSION)
    monkeypatch.setenv("TRADINGAGENTS_FORK_HOME", str(tmp_path / "forkhome"))

    def use(script="grok_x_ok"):
        monkeypatch.setenv("FAKE_CLI_SCRIPT", script)
        x_grok.reset_version_cache()

    use()

    def calls():
        rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return [r for r in rows if "--version" not in r["argv"]]

    use.calls = calls
    return use


def run():
    return fetch_x_sentiment("NVDA", TODAY, now=NOW)


@pytest.mark.unit
def test_x_grok_imports_no_private_grok_build_names():
    tree = ast.parse(Path(x_grok.__file__).read_text("utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.endswith("grok_build"):
            assert not [a.name for a in node.names if a.name.startswith("_")]


@pytest.mark.unit
def test_public_helpers_exist_documented_and_aliased():
    for public, private in (
        ("NO_TOOL_RE", "_NO_TOOL"),
        ("classify_failure", "_classify"),
        ("json_in_text", "_json_in_text"),
    ):
        assert getattr(grok_build, public) is getattr(grok_build, private)
    assert grok_build.classify_failure.__doc__ and grok_build.json_in_text.__doc__
    assert grok_build.json_in_text('x {"a": 1} y') == {"a": 1}


@pytest.mark.unit
@pytest.mark.parametrize("text", [
    "HTTP 500 model is currently at capacity", "503 Service Unavailable: overloaded", "at capacity",
])
def test_classify_capacity(text):
    err = grok_build.classify_failure(1, text, "")
    assert err.category == "provider_capacity" and err.returncode == 1


@pytest.mark.unit
def test_classify_rate_limit_wins_over_capacity_words():
    assert grok_build.classify_failure(1, "429 too many requests, at capacity", "").category == "rate_limited"


@pytest.mark.unit
def test_capacity_stderr_maps_to_provider_capacity(fake):
    fake("grok_x_capacity")
    result = run()
    assert (result.status, result.reason) == ("unavailable", "provider_capacity")
    assert "wall_ms" in result.usage and result.usage["wall_ms"] >= 0


@pytest.mark.unit
def test_capacity_error_event_keeps_usage_and_tools(fake):
    fake("grok_x_capacity_stream")
    result = run()
    assert (result.status, result.reason) == ("unavailable", "provider_capacity")
    assert result.usage["total_tokens"] == 42 and result.usage["wall_ms"] >= 0
    assert result.x_tools == ["x_keyword_search"]


@pytest.mark.unit
def test_timeout_with_capacity_stderr_is_capacity(fake, monkeypatch):
    def boom(*a, **k):
        raise subprocess.TimeoutExpired("grok", 1, output=b"", stderr=b"HTTP 500 model is currently at capacity")

    fake("grok_x_ok")
    monkeypatch.setattr(x_grok.subprocess, "run", lambda argv, **k: (
        boom() if "--version" not in argv else subprocess.CompletedProcess(argv, 0, x_grok.TESTED_GROK_VERSION, "")
    ))
    result = run()
    assert result.reason == "provider_capacity" and "wall_ms" in result.usage


@pytest.mark.unit
def test_plain_timeout_stays_timeout(fake, monkeypatch):
    def boom(argv, **k):
        if "--version" in argv:
            return subprocess.CompletedProcess(argv, 0, x_grok.TESTED_GROK_VERSION, "")
        raise subprocess.TimeoutExpired("grok", 1)

    monkeypatch.setattr(x_grok.subprocess, "run", boom)
    assert run().reason == "timeout"


@pytest.mark.unit
@pytest.mark.parametrize("script,reason", [
    ("grok_x_ok", None), ("grok_x_not_run", "x_not_run"), ("grok_x_tool_leak", "tools_unverified"),
    ("grok_x_invalid", "invalid_output"),
])
def test_usage_and_wall_ms_on_every_outcome(fake, script, reason):
    fake(script)
    result = run()
    assert result.reason == reason
    assert result.usage.get("total_tokens", 0) > 0 and result.usage["wall_ms"] >= 0


@pytest.mark.unit
def test_live_shape_label_toolname_uses_rawoutput_name(fake):
    """Live 2026-10-25: tool_call.toolName was the display label "X search:"; the real tool
    name is only in the completed update's rawOutput.name."""
    fake("grok_x_label_toolname")
    result = run()
    assert result.status == "ok", result.reason
    assert result.x_tools == ["x_keyword_search", "x_semantic_search"]


@pytest.mark.unit
def test_label_toolname_without_rawoutput_name_still_fails_closed(fake):
    fake("grok_x_label_only_leak")
    result = run()
    assert (result.status, result.reason) == ("unavailable", "tools_unverified")


@pytest.mark.unit
def test_usage_wall_ms_json_roundtrip(fake):
    result = run()
    assert json.loads(result.model_dump_json())["usage"]["wall_ms"] >= 0


@pytest.mark.unit
def test_cached_result_reuses_usage_without_new_call(fake):
    first = run()
    second = run()
    assert second.usage == first.usage and len(fake.calls()) == 1


@pytest.mark.unit
def test_provider_error_has_no_cli_text():
    err = grok_build.classify_failure(1, "leaky.person@example.com at capacity", "")
    assert "leaky" not in str(err) and isinstance(err, ProviderError)
