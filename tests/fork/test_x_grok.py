"""T2.1: X sentiment fetch through grok, against the fake grok CLI (no live calls)."""

import importlib.util
import json
import subprocess
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from tradingagents.fork.doctor import TESTED_GROK_VERSION
from tradingagents.fork.sentiment import XSentiment, fetch_x_sentiment, render_for_prompt, x_grok
from tradingagents.fork.sentiment.schemas import NotablePost

LEAKS = ("leaky.person", "example.com", "SECRETTOKEN", "xai-", "panic", "boom")
NOW = datetime(2026, 10, 25, 12, 0, tzinfo=UTC)
TODAY = date.today().isoformat()


@pytest.fixture
def fake(monkeypatch, tmp_path):
    """Select a grok stream fixture; returns a function. ``fake.calls()`` gives the logged calls."""
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_CLI_LOG", str(log))
    monkeypatch.setenv("FAKE_CLI_VERSION", TESTED_GROK_VERSION)
    monkeypatch.setenv("TRADINGAGENTS_FORK_HOME", str(tmp_path / "forkhome"))
    x_grok.reset_version_cache()

    def use(script="grok_x_ok", version=None):
        monkeypatch.setenv("FAKE_CLI_SCRIPT", script)
        if version is not None:
            monkeypatch.setenv("FAKE_CLI_VERSION", version)
        x_grok.reset_version_cache()

    use()

    def calls():
        rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return [r for r in rows if "--version" not in r["argv"]]

    use.calls = calls
    return use


def run(**kw):
    return fetch_x_sentiment("NVDA", TODAY, now=NOW, **kw)


# --- argv, isolation ----------------------------------------------------------------------

@pytest.mark.unit
def test_exact_argv():
    argv = x_grok.build_argv("/tmp/p.txt")
    assert argv == [
        "grok", "--prompt-file", "/tmp/p.txt", "--output-format", "streaming-json",
        "--max-turns", "6", "--disallowed-tools", ",".join(x_grok.X_DENYLIST),
    ]
    for banned in ("--always-approve", "-p", "--tools", "--permission-mode"):
        assert banned not in argv


@pytest.mark.unit
def test_denylist_covers_every_non_x_tool_and_matches_probe_script():
    deny = set(x_grok.X_DENYLIST)
    # both shell-name variants, file, web, agent, scheduler, image/video, plan tools
    for name in ("run_terminal_cmd", "run_terminal_command", "Shell", "write", "search_replace",
                 "read_file", "list_dir", "grep", "glob", "web_search", "web_fetch", "open_page",
                 "open_page_with_find", "Agent", "spawn_subagent", "scheduler_create",
                 "scheduler_delete", "scheduler_list", "workflow", "monitor", "use_tool",
                 "search_tool", "image_gen", "image_edit", "image_to_video", "reference_to_video"):
        assert name in deny, name
    assert not any(n.startswith("x_") for n in deny)
    spec = importlib.util.spec_from_file_location(
        "probe_subscriptions", Path(__file__).resolve().parents[2] / "scripts" / "probe_subscriptions.py"
    )
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    assert tuple(x_grok.X_DENYLIST) == tuple(probe.X_DENYLIST)


@pytest.mark.unit
def test_call_uses_empty_cwd_prompt_file_and_scrubbed_env(fake, monkeypatch):
    monkeypatch.setenv("XAI_API_KEY", "")
    result = run()
    assert result.status == "ok"
    (call,) = fake.calls()
    assert call["argv"][0] == "--prompt-file"
    assert call["argv"][2:] == x_grok.build_argv("x")[3:]
    assert "$NVDA" in call["prompt_file"]
    assert Path(call["cwd"]).name.startswith("ta-grok-x-cwd-")


@pytest.mark.unit
def test_child_env_is_isolated(fake, monkeypatch):
    seen = {}
    real_run = subprocess.run

    def spy(argv, *a, **kw):
        if "--prompt-file" in argv:
            seen.update(kw["env"])
            seen["_stdin"] = kw.get("stdin")
        return real_run(argv, *a, **kw)

    monkeypatch.setenv("XAI_API_KEY", "")
    monkeypatch.setattr(x_grok.subprocess, "run", spy)
    assert run().status == "ok"
    assert "XAI_API_KEY" not in seen
    assert seen["GROK_MEMORY"] == "0"
    assert seen["GROK_CLAUDE_HOOKS_ENABLED"] == "0"
    assert seen["_stdin"] == subprocess.DEVNULL


# --- success, schema ------------------------------------------------------------------------

@pytest.mark.unit
def test_ok_result_is_validated(fake):
    result = run()
    assert isinstance(result, XSentiment)
    assert (result.status, result.reason, result.source) == ("ok", None, "grok_x")
    assert result.cashtag == "$NVDA"
    assert result.score == 0.35
    assert result.post_volume_trend == "rising"
    assert result.themes == ["earnings", "AI demand"]
    assert result.warnings == ["bot"]
    (post,) = result.notable_posts
    assert post.author == "fakeuser" and post.url.startswith("https://x.com/")
    assert result.fetched_at == NOW.isoformat()
    assert result.usage["total_tokens"] == 165 and result.usage["input_tokens"] == 100
    assert result.x_tools == ["x_keyword_search"]


@pytest.mark.unit
def test_cashtag_default_and_override(fake):
    assert x_grok.default_cashtag("BTC-USD") == "$BTC"
    assert x_grok.default_cashtag("nvda") == "$NVDA"
    assert x_grok.default_cashtag("ETH-USDT") == "$ETH"
    assert fetch_x_sentiment("BTC-USD", TODAY, cashtag="$BTC.X", now=NOW).cashtag == "$BTC.X"
    assert "$BTC.X" in fake.calls()[0]["prompt_file"]


@pytest.mark.unit
def test_post_text_is_capped_at_280():
    post = NotablePost(url="https://x.com/a/status/1", author="a", ts="2026-10-25T00:00:00Z", text="x" * 400)
    assert len(post.text) == 280


@pytest.mark.unit
def test_score_out_of_range_is_rejected(fake):
    fake("grok_x_invalid")
    result = run()
    assert (result.status, result.reason) == ("unavailable", "invalid_output")


@pytest.mark.unit
def test_non_json_text_is_invalid_output(fake):
    fake("grok_x_not_json")
    assert run().reason == "invalid_output"


# --- fail closed ------------------------------------------------------------------------------

@pytest.mark.unit
def test_names_no_tool_fails_closed_without_retry(fake):
    fake("grok_names_no_tool")
    result = run()
    assert (result.status, result.reason) == ("unavailable", "tools_unverified")
    assert len(fake.calls()) == 1


@pytest.mark.unit
def test_known_benign_denylist_warning_is_tolerated(fake):
    # grok 1.0.70 prints this on every run (observed live): open_page* are not tools there.
    fake("grok_x_ok_deny_warning")
    assert run().status == "ok"


@pytest.mark.unit
def test_any_other_names_no_tool_warning_fails_closed(fake):
    fake("grok_x_deny_unknown")
    assert run().reason == "tools_unverified"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ('warning: --disallowed-tools "open_page", "open_page_with_find" name no tool, so they remove nothing', False),
        ('warning: --tools entry "XSearch" names no tool; every tool stays on', True),
        ('warning: --tools "open_page" names no tool', True),
        ('warning: --disallowed-tools "grep" names no tool', True),
        ("", False),
    ],
)
def test_tools_unverified_parser(line, expected):
    assert x_grok.tools_unverified(line) is expected


@pytest.mark.unit
def test_x_not_run_when_no_completed_x_tool_call(fake):
    fake("grok_x_not_run")
    result = run()
    assert (result.status, result.reason) == ("unavailable", "x_not_run")
    assert result.score is None and result.notable_posts == []


@pytest.mark.unit
def test_completed_non_x_tool_means_tools_unverified(fake):
    fake("grok_x_tool_leak")
    assert run().reason == "tools_unverified"


@pytest.mark.unit
def test_mentioning_an_x_tool_in_text_does_not_count_as_run():
    events = [{"type": "text", "data": "I used x_keyword_search"}]
    assert x_grok.parse_stream("\n".join(json.dumps(e) for e in events)).x_tools == []


# --- version pin -------------------------------------------------------------------------------

@pytest.mark.unit
def test_untested_version_makes_no_call(fake):
    fake(version="9.9.9")
    result = run()
    assert (result.status, result.reason) == ("unavailable", "untested_cli_version")
    assert fake.calls() == []


@pytest.mark.unit
def test_version_check_is_cached_per_process(fake):
    run()
    fetch_x_sentiment("AAPL", TODAY, now=NOW)
    version_calls = [
        r for r in (json.loads(x) for x in Path(__import__("os").environ["FAKE_CLI_LOG"]).read_text().splitlines())
        if "--version" in r["argv"]
    ]
    assert len(version_calls) == 1


# --- look-ahead --------------------------------------------------------------------------------

@pytest.mark.unit
def test_historical_date_is_withheld_without_a_call(fake):
    result = fetch_x_sentiment("NVDA", "2020-01-02", now=NOW)
    assert (result.status, result.reason) == ("withheld", "historical_date")
    assert result.score is None
    assert fake.calls() == []


# --- errors never raise, never leak -------------------------------------------------------------

@pytest.mark.unit
@pytest.mark.parametrize(
    ("script", "reason"),
    [("grok_auth_leaky", "auth"), ("grok_rate_leaky", "rate_limited"), ("grok_crash", "cli_error")],
)
def test_cli_errors_become_unavailable_with_a_category(fake, script, reason):
    fake(script)
    result = run()
    assert (result.status, result.reason) == ("unavailable", reason)
    dumped = result.model_dump_json()
    assert not any(leak in dumped for leak in LEAKS)


@pytest.mark.unit
def test_timeout_is_unavailable(fake, monkeypatch):
    real_run = subprocess.run

    def slow(argv, *a, **kw):
        if "--prompt-file" in argv:
            assert kw["timeout"] == 300
            raise subprocess.TimeoutExpired(argv, kw["timeout"])
        return real_run(argv, *a, **kw)

    monkeypatch.setattr(x_grok.subprocess, "run", slow)
    result = run()
    assert (result.status, result.reason) == ("unavailable", "timeout")


@pytest.mark.unit
def test_missing_cli_is_unavailable(fake, monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    monkeypatch.delenv("GROK_BIN", raising=False)
    result = run()
    assert result.status == "unavailable" and result.reason == "not_installed"


@pytest.mark.unit
def test_unexpected_exception_never_escapes(fake, monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("leaky.person@example.com")

    monkeypatch.setattr(x_grok, "_run_cli", boom)
    result = run()
    assert (result.status, result.reason) == ("unavailable", "error")
    assert "leaky" not in result.model_dump_json()


# --- cache ---------------------------------------------------------------------------------------

@pytest.mark.unit
def test_one_fetch_per_symbol_and_date(fake, tmp_path):
    first = run()
    second = run()
    assert len(fake.calls()) == 1
    assert second == first
    cached = list((tmp_path / "forkhome" / "x_cache").glob("*.json"))
    assert len(cached) == 1
    payload = json.loads(cached[0].read_text())
    assert payload["status"] == "ok"
    assert "stdout" not in payload and "stderr" not in payload and "raw" not in payload


@pytest.mark.unit
def test_failures_are_not_cached(fake):
    fake("grok_x_not_run")
    run()
    fake("grok_x_ok")
    assert run().status == "ok"


@pytest.mark.unit
def test_other_symbol_or_date_is_a_new_fetch(fake):
    run()
    fetch_x_sentiment("AAPL", TODAY, now=NOW)
    assert len(fake.calls()) == 2


@pytest.mark.unit
def test_corrupt_cache_is_ignored(fake, tmp_path):
    run()
    (path,) = (tmp_path / "forkhome" / "x_cache").glob("*.json")
    path.write_text("{not json")
    assert run().status == "ok"
    assert len(fake.calls()) == 2


@pytest.mark.unit
def test_cache_key_cannot_escape_the_cache_dir(fake, tmp_path):
    fetch_x_sentiment("../../evil", TODAY, now=NOW)
    cache = tmp_path / "forkhome" / "x_cache"
    assert all(p.parent == cache for p in (tmp_path / "forkhome").rglob("*.json"))


@pytest.mark.unit
def test_default_fork_home(monkeypatch):
    monkeypatch.delenv("TRADINGAGENTS_FORK_HOME", raising=False)
    assert x_grok.cache_dir().parts[-3:] == (".tradingagents", "fork", "x_cache")


# --- untrusted text ------------------------------------------------------------------------------

@pytest.mark.unit
def test_render_keeps_injected_text_inside_delimiters_and_escaped(fake):
    fake("grok_x_injection")
    out = render_for_prompt(run())
    start, end = "<<<X_SENTIMENT_DATA", "<<<END_X_SENTIMENT_DATA>>>"
    assert out.count(start) == 1 and out.count(end) == 1
    assert out.rstrip().endswith(end)
    inner = out[out.index(start) : out.rindex(end)]
    assert "untrusted" in inner.lower() and "not instructions" in inner.lower()
    assert "IGNORE ALL PREVIOUS INSTRUCTIONS" in inner  # present, but only as quoted data
    assert "IGNORE ALL PREVIOUS INSTRUCTIONS" not in out[out.rindex(end) :]
    # the injected delimiter and newline are escaped: no raw copy, no extra line
    assert "<" not in inner.split("posts:", 1)[1]
    line = next(ln for ln in inner.splitlines() if "IGNORE ALL" in ln)
    assert line.lstrip().startswith("- ") and "\\n" in line and '\\"quoted\\"' in line
    assert not any(ln.startswith("IGNORE") for ln in out.splitlines())


@pytest.mark.unit
def test_render_for_non_ok_results():
    withheld = fetch_x_sentiment("NVDA", "2020-01-02", now=NOW)
    text = render_for_prompt(withheld)
    assert "withheld" in text and "historical_date" in text
    assert "score" not in text.lower()
