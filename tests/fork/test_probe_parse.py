"""Parsers of scripts/probe_subscriptions.py, on small recorded samples (no CLI, no network)."""

import importlib.util
import json
from pathlib import Path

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
    assert "--strict-mcp-config" in printed and "x_keyword_search" in printed


def test_plan_is_isolated_and_bounded():
    calls = probe.plan()
    assert len(calls) <= 6
    for call in calls:
        if call["argv"][0] == "claude":
            for flag in ("--tools", "--setting-sources", "--strict-mcp-config",
                         "--disable-slash-commands", "--no-session-persistence"):
                assert flag in call["argv"]
        assert "--always-approve" not in call["argv"]
