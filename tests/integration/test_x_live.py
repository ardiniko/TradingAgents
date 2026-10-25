"""T2.7: one live X fetch for NVDA through the real grok CLI (``-m integration``).

Run: ``uv run pytest -m integration tests/integration/test_x_live.py -s``

Verifies live that ``tools_unverified()`` lets a healthy run through (T2.1 fix) and that the
denylist held (no completed non-``x_*`` tool call). Budget: ONE live call, plus one retry
only after a ``provider_capacity`` outcome (MISTAKES #18). Prints numbers and categories
only, never post text, tokens or emails (MISTAKES #11, #19).
"""

from __future__ import annotations

import json
from datetime import date

import pytest

from tradingagents.fork.sentiment import fetch_x_sentiment, x_grok

pytestmark = pytest.mark.integration


def test_live_x_fetch_nvda_runs_x_tools_only(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TRADINGAGENTS_FORK_HOME", str(tmp_path / "forkhome"))  # no cache hit
    monkeypatch.delenv("GROK_BIN", raising=False)
    x_grok.reset_version_cache()
    streams: list[x_grok.StreamResult] = []
    real_parse = x_grok.parse_stream

    counts: dict[str, int] = {}

    def spy(raw: str) -> x_grok.StreamResult:
        names: dict[str, str] = {}  # tool names and counts only; never event content
        for line in raw.splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            if ev.get("type") == "tool_call" and isinstance(ev.get("toolName"), str):
                names[str(ev.get("toolCallId"))] = ev["toolName"]
            elif ev.get("type") == "tool_call_update" and ev.get("status") == "completed":
                raw_out = ev.get("rawOutput")
                name = (raw_out.get("name") if isinstance(raw_out, dict) else None) or names.get(
                    str(ev.get("toolCallId")), "?"
                )
                counts[name] = counts.get(name, 0) + 1
        streams.append(real_parse(raw))
        return streams[-1]

    monkeypatch.setattr(x_grok, "parse_stream", spy)

    result = fetch_x_sentiment("NVDA", date.today().isoformat())
    summary = {
        "status": result.status,
        "reason": result.reason,
        "wall_ms": result.usage.get("wall_ms"),
        "total_tokens": result.usage.get("total_tokens"),
        "usage": result.usage,
        "x_tools": result.x_tools,
        "completed_calls": counts,
        "foreign_tools": streams[-1].foreign_tools if streams else None,
    }
    with capsys.disabled():
        print("\nX_LIVE " + json.dumps(summary, sort_keys=True))

    if result.reason == "provider_capacity":
        pytest.skip("xAI provider_capacity: rerun once (MISTAKES #18 budget)")

    assert result.status == "ok", (result.status, result.reason)
    assert result.x_tools, "no completed x_* tool call"  # (a)
    assert all(t.startswith("x_") for t in result.x_tools)
    assert streams and streams[-1].foreign_tools == []  # (b) denylist held
    assert result.usage.get("wall_ms", 0) > 0 and result.usage.get("total_tokens", 0) > 0
