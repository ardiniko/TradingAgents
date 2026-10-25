"""Parsers of scripts/probe_subscriptions.py, on small recorded samples (no CLI, no network)."""

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "probe_subscriptions", Path(__file__).resolve().parents[2] / "scripts" / "probe_subscriptions.py"
)
probe = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(probe)

CLAUDE_SAMPLE = json.dumps({
    "type": "result", "is_error": False, "duration_ms": 2300, "result": "pong",
    "structured_output": {"answer": "pong", "ok": True}, "total_cost_usd": 0.002,
    "usage": {"input_tokens": 3, "cache_creation_input_tokens": 1100,
              "cache_read_input_tokens": 0, "output_tokens": 12},
})
GROK_SAMPLE = json.dumps({
    "text": "pong", "stopReason": "end_turn", "sessionId": "s", "requestId": "r",
    "usage": {"input_tokens": 12500, "output_tokens": 5}, "total_cost_usd": 0.01,
    "modelUsage": {"grok-4.7": {"inputTokens": 12500}},
})
GROK_X_SAMPLE = json.dumps({
    "text": "About 1,000 posts.", "stopReason": "end_turn",
    "usage": {"inputTokens": 20000, "outputTokens": 90},
    "toolCalls": [{"name": "x_keyword_search"}],
})


def test_claude_parse():
    out = probe.parse_claude_json(CLAUDE_SAMPLE)
    assert out["text"] == "pong"
    assert out["structured"] == {"answer": "pong", "ok": True}
    assert out["cache_creation_tokens"] == 1100
    assert out["output_tokens"] == 12
    assert out["duration_ms"] == 2300
    assert not out["is_error"]


def test_grok_parse_no_x_tools():
    out = probe.parse_grok_json(GROK_SAMPLE)
    assert out["text"] == "pong"
    assert out["tokens"]["input_tokens"] == 12500
    assert out["x_tools_ran"] is False
    assert "stopReason" in out["top_level_keys"]


def test_grok_parse_detects_x_tools_outside_text():
    assert probe.parse_grok_json(GROK_X_SAMPLE)["x_tools_seen"] == ["x_keyword_search"]


def test_grok_text_mention_is_not_a_run():
    raw = json.dumps({"text": "I used x_keyword_search", "usage": {}})
    assert probe.parse_grok_json(raw)["x_tools_ran"] is False


STREAM_SAMPLE = "\n".join(json.dumps(e) for e in [
    {"type": "available_commands", "tools": ["todo_write"]},
    {"type": "tool_call", "toolCallId": "c1", "title": "X search:", "toolName": "X search:",
     "status": "in_progress"},
    {"type": "tool_call_update", "toolCallId": "c1", "status": "completed",
     "rawOutput": {"name": "x_keyword_search", "input": "{}"}},
    {"type": "text", "text": "About 1,100 "},
    {"type": "text", "text": "posts."},
    {"type": "end", "stopReason": "end_turn", "num_turns": 2, "total_cost_usd": 0.04,
     "usage": {"input_tokens": 16795, "output_tokens": 1803}},
]) + "\nnot json\n"


def test_grok_stream_detects_completed_x_search():
    out = probe.parse_grok_stream(STREAM_SAMPLE)
    assert out["x_tools_ran"] is True
    assert out["x_tools_seen"] == ["x_keyword_search"]
    assert out["text"] == "About 1,100 posts."
    assert out["tokens"]["input_tokens"] == 16795
    assert out["num_turns"] == 2


def test_grok_stream_pending_call_is_not_a_run():
    pending = json.dumps({"type": "tool_call", "title": "X search:", "status": "in_progress"})
    assert probe.parse_grok_stream(pending)["x_tools_ran"] is False


def test_dry_run_prints_argv_and_runs_nothing(capsys, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("must not execute")

    monkeypatch.setattr(probe.subprocess, "run", boom)
    assert probe.main([]) == 0
    printed = capsys.readouterr().out
    assert "--strict-mcp-config" in printed and "--disallowed-tools" in printed


def test_plan_is_isolated_and_bounded():
    calls = probe.plan()
    assert len(calls) <= 6
    for call in calls:
        if call["argv"][0] == "claude":
            for flag in ("--tools", "--setting-sources", "--strict-mcp-config",
                         "--disable-slash-commands", "--no-session-persistence"):
                assert flag in call["argv"]
        assert "--always-approve" not in call["argv"]


# --- T0.5: safe to rerun ----------------------------------------------------------------

EXPECTED_DENYLIST = (
    "web_search", "open_page", "open_page_with_find", "run_terminal_command", "read_file",
    "search_replace", "list_dir", "grep", "kill_command_or_subagent", "todo_write",
    "get_command_or_subagent_output", "spawn_subagent", "scheduler_create", "scheduler_delete",
    "scheduler_list", "monitor", "search_tool", "use_tool", "workflow", "enter_plan_mode",
    "exit_plan_mode", "ask_user_question", "send_feedback", "web_fetch", "image_gen",
    "image_edit", "image_to_video", "reference_to_video", "write",
    "run_terminal_cmd", "Shell", "Agent", "glob",
)


def test_denylist_is_exact_and_keeps_x_tools():
    assert tuple(probe.X_DENYLIST) == EXPECTED_DENYLIST
    assert not [n for n in probe.X_DENYLIST if n.startswith("x_")]
    for name in probe.X_TOOLS:
        assert name not in probe.X_DENYLIST


def test_plan_has_no_allowlist_call_and_uses_denylist():
    names = [c["name"] for c in probe.plan()]
    assert "grok-x-allowlist" not in names
    deny = next(c for c in probe.plan() if c["name"] == "grok-x-denylist-stream")
    assert ",".join(EXPECTED_DENYLIST) in deny["argv"]


def _fake_run(returncode=0, stdout="", stderr=""):
    def run(*a, **k):
        return subprocess.CompletedProcess(a, returncode, stdout, stderr)

    return run


CALL = {"name": "grok-x", "argv": ["grok", "-p", "x"], "stdin": None}


@pytest.mark.parametrize("rc", [0, 1])
def test_names_no_tool_aborts_probe(monkeypatch, rc):
    monkeypatch.setattr(
        probe.subprocess, "run", _fake_run(rc, "{}", "warning: --tools XSearch Names No Tool, all on")
    )
    with pytest.raises(probe.ProbeAbort):
        probe.run_cli(CALL, "/tmp")


def test_live_stops_after_abort_and_exits_nonzero(monkeypatch, tmp_path):
    calls = []

    def run(argv, **k):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", "names no tool")

    monkeypatch.setattr(probe.subprocess, "run", run)
    monkeypatch.setattr(probe, "run_chatgpt", lambda m: pytest.fail("must not run"))
    assert probe.main(["--live"], out_dir=tmp_path) != 0
    assert len(calls) == 1
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "stderr,cat",
    [
        ("401 Unauthorized: please login", "auth"),
        ("HTTP 429 rate limit exceeded", "rate_limit"),
        ("request timed out", "timeout"),
        ("segfault", "other"),
    ],
)
def test_classify_error(stderr, cat):
    assert probe.classify_error(stderr) == cat


def test_no_raw_stderr_in_rendered_markdown(monkeypatch):
    secret = "someone@example.com sk-ant-abc123DEF456ghi789 eyJhbGciOiJIUzI1NiJ9.payload.sig"
    monkeypatch.setattr(
        probe.subprocess, "run", _fake_run(1, "stdout " + secret, "401 unauthorized " + secret)
    )
    result = probe.run_cli(CALL, "/tmp")
    assert result["ok"] is False and result["rc"] == 1
    md = probe.render([result], [CALL], "2026-01-01")
    for frag in ("someone@example.com", "sk-ant", "eyJ", "stdout"):
        assert frag not in md and frag not in json.dumps(result)
    assert "rc 1" in md and "auth" in md


def _stub_live(monkeypatch):
    monkeypatch.setattr(probe.subprocess, "run", _fake_run(0, GROK_SAMPLE))
    monkeypatch.setattr(probe, "run_chatgpt", lambda m: {"name": "chatgpt-provider", "ok": True})


def test_live_refuses_existing_file(monkeypatch, tmp_path, capsys):
    _stub_live(monkeypatch)
    existing = tmp_path / f"{probe.dt.date.today().isoformat()}.md"
    existing.write_text("recorded")
    assert probe.main(["--live"], out_dir=tmp_path) == 2
    assert existing.read_text() == "recorded"
    assert "already exists" in capsys.readouterr().err


def test_live_suffix_writes_new_file(monkeypatch, tmp_path):
    _stub_live(monkeypatch)
    date = probe.dt.date.today().isoformat()
    (tmp_path / f"{date}.md").write_text("recorded")
    assert probe.main(["--live", "--suffix", "rerun"], out_dir=tmp_path) == 0
    assert (tmp_path / f"{date}-rerun.md").exists()
    assert (tmp_path / f"{date}.md").read_text() == "recorded"
    assert probe.main(["--live", "--suffix", "rerun"], out_dir=tmp_path) == 2


def test_suffix_rejects_path_chars(tmp_path):
    with pytest.raises(SystemExit):
        probe.main(["--live", "--suffix", "../x"], out_dir=tmp_path)
