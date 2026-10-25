"""Probe the owner's subscription CLIs (claude -p, grok -p, chatgpt provider).

    uv run python scripts/probe_subscriptions.py          # print planned argv only
    uv run python scripts/probe_subscriptions.py --live   # <= 6 cheap calls, writes docs/probes/<date>.md

The output records argv, wall ms, token counts and whether the X tools ran. It never
records prompts' answers beyond a short excerpt, tokens, credentials or emails.
Never reads any credential file; the chatgpt call goes through upstream's provider code.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

X_TOOLS = ("x_keyword_search", "x_semantic_search", "x_thread_fetch", "x_user_search")
# X search is a backend tool: it survives a denylist but is not selectable by --tools.
# Every non-X tool from the measured 2026-10-25 grok listing, plus doc IDs/aliases.
X_DENYLIST = (
    "web_search", "open_page", "open_page_with_find", "run_terminal_command", "read_file",
    "search_replace", "list_dir", "grep", "kill_command_or_subagent", "todo_write",
    "get_command_or_subagent_output", "spawn_subagent", "scheduler_create", "scheduler_delete",
    "scheduler_list", "monitor", "search_tool", "use_tool", "workflow", "enter_plan_mode",
    "exit_plan_mode", "ask_user_question", "send_feedback", "web_fetch", "image_gen",
    "image_edit", "image_to_video", "reference_to_video", "write",
    "run_terminal_cmd", "Shell", "Agent", "glob",
)
X_DENYLIST_ARG = ",".join(X_DENYLIST)
CLAUDE_SYSTEM = "You are a terse probe. Answer in at most ten words."
SCHEMA = json.dumps(
    {
        "type": "object",
        "properties": {"answer": {"type": "string"}, "ok": {"type": "boolean"}},
        "required": ["answer", "ok"],
    }
)
CLAUDE_ISOLATION = [
    "--tools", "",
    "--setting-sources", "",
    "--strict-mcp-config",
    "--disable-slash-commands",
    "--exclude-dynamic-system-prompt-sections",
    "--no-session-persistence",
    "--output-format", "json",
    "--system-prompt", CLAUDE_SYSTEM,
]
X_PROMPT = (
    "Use your X search tools. How many posts mentioning $NVDA were published in the "
    "last 24 hours? Reply with one number and one short sentence."
)
PLAIN_PROMPT = "Reply with the single word: pong."


def plan() -> list[dict]:
    """The calls --live would make: name, argv, stdin text."""
    return [
        {"name": "claude-plain", "argv": ["claude", "-p", "--model", "haiku", *CLAUDE_ISOLATION],
         "stdin": PLAIN_PROMPT},
        {"name": "claude-schema",
         "argv": ["claude", "-p", "--model", "haiku", *CLAUDE_ISOLATION, "--json-schema", SCHEMA],
         "stdin": "Set answer to 'pong' and ok to true."},
        {"name": "grok-no-tools",
         "argv": ["grok", "-p", PLAIN_PROMPT, "--output-format", "json", "--tools", ""],
         "stdin": None},
        {"name": "grok-x-denylist-stream",
         "argv": ["grok", "-p", X_PROMPT, "--output-format", "streaming-json",
                  "--disallowed-tools", X_DENYLIST_ARG, "--max-turns", "6"],
         "stdin": None},
        {"name": "chatgpt-provider", "argv": ["<tradingagents.llm_clients chatgpt provider>"],
         "stdin": PLAIN_PROMPT},
    ]


# --- parsers (unit-tested on recorded samples) ----------------------------------------

def _num(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def parse_claude_json(raw: str) -> dict:
    """`claude -p --output-format json` -> text, structured, token counts, cost."""
    data = json.loads(raw)
    usage = data.get("usage") or {}
    return {
        "text": data.get("result") or "",
        "structured": data.get("structured_output"),
        "is_error": bool(data.get("is_error")),
        "input_tokens": _num(usage.get("input_tokens")),
        "cache_creation_tokens": _num(usage.get("cache_creation_input_tokens")),
        "cache_read_tokens": _num(usage.get("cache_read_input_tokens")),
        "output_tokens": _num(usage.get("output_tokens")),
        "duration_ms": _num(data.get("duration_ms")),
        "cost_usd": data.get("total_cost_usd"),
    }


def _walk(node, found: set[str]) -> None:
    """Collect every X tool name that appears as a key or exact string value."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key in X_TOOLS:
                found.add(key)
            _walk(value, found)
    elif isinstance(node, list):
        for item in node:
            _walk(item, found)
    elif isinstance(node, str) and node in X_TOOLS:
        found.add(node)


def parse_grok_json(raw: str) -> dict:
    """`grok -p --output-format json` -> text, token counts, cost, X tools seen.

    X tools count as run only when named outside the answer text (usage, modelUsage or
    any other structured field): a model that merely mentions a tool does not count.
    """
    data = json.loads(raw)
    usage = data.get("usage") or {}
    seen: set[str] = set()
    _walk({k: v for k, v in data.items() if k != "text"}, seen)
    tokens = {
        key: _num(usage.get(key))
        for key in ("input_tokens", "output_tokens", "total_tokens", "cache_read_input_tokens",
                    "cache_creation_input_tokens", "reasoning_tokens")
        if key in usage
    }
    return {
        "text": data.get("text") or "",
        "structured": data.get("structured_output"),
        "stop_reason": data.get("stopReason"),
        "top_level_keys": sorted(data),
        "usage_keys": sorted(usage),
        "tokens": tokens,
        "cost_usd": data.get("total_cost_usd"),
        "x_tools_seen": sorted(seen),
        "x_tools_ran": bool(seen),
    }


def parse_grok_stream(raw: str) -> dict:
    """`grok -p --output-format streaming-json` (JSON lines) -> text, tokens, X tools run.

    An X search shows as a `tool_call` titled "X search:" whose completed `tool_call_update`
    carries `rawOutput.name` (e.g. x_keyword_search). Only completed calls count as run.
    """
    text: list[str] = []
    end: dict = {}
    titles: set[str] = set()
    x_names: set[str] = set()
    for line in raw.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "text":
            text.append(str(event.get("text") or event.get("content") or ""))
        elif kind == "tool_call":
            titles.add(str(event.get("toolName") or event.get("title")))
        elif kind == "tool_call_update" and event.get("status") == "completed":
            raw_out = event.get("rawOutput")
            name = raw_out.get("name") if isinstance(raw_out, dict) else None
            if name in X_TOOLS:
                x_names.add(name)
        elif kind == "end":
            end = event
    usage = end.get("usage") or {}
    return {
        "text": "".join(text),
        "stop_reason": end.get("stopReason"),
        "num_turns": end.get("num_turns"),
        "tool_titles": sorted(titles),
        "tokens": {k: _num(v) for k, v in usage.items()},
        "cost_usd": end.get("total_cost_usd"),
        "x_tools_seen": sorted(x_names),
        "x_tools_ran": bool(x_names),
        "top_level_keys": sorted(end),
        "usage_keys": sorted(usage),
    }


# --- live runs ------------------------------------------------------------------------

class ProbeAbort(RuntimeError):
    """A CLI said a tool name is unknown: its flags are wrong, so stop making calls."""


def classify_error(stderr: str) -> str:
    """Coarse category from keywords only; the stderr text itself is never kept."""
    low = (stderr or "").lower()
    if any(k in low for k in ("unauthorized", "401", "403", "login", "log in", "sign in",
                              "credential", "authenticat", "api key", "forbidden")):
        return "auth"
    if any(k in low for k in ("rate limit", "rate_limit", "429", "too many requests", "quota")):
        return "rate_limit"
    if any(k in low for k in ("timed out", "timeout")):
        return "timeout"
    return "other"


def run_cli(call: dict, cwd: str, timeout: int = 300) -> dict:
    started = time.monotonic()
    try:
        proc = subprocess.run(call["argv"], input=call["stdin"], capture_output=True, text=True,
                              cwd=cwd, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return {"name": call["name"], "ok": False, "category": "timeout",
                "wall_ms": int((time.monotonic() - started) * 1000), "error": "timeout"}
    except OSError:
        return {"name": call["name"], "ok": False, "category": "other",
                "wall_ms": int((time.monotonic() - started) * 1000), "error": "other"}
    if "names no tool" in (proc.stderr or "").lower():
        raise ProbeAbort(f"{call['name']}: CLI reports a tool name it does not know")
    wall = int((time.monotonic() - started) * 1000)
    result = {"name": call["name"], "wall_ms": wall, "rc": proc.returncode, "ok": proc.returncode == 0}
    if proc.returncode != 0:
        category = classify_error(proc.stderr)
        result.update(category=category, error=f"rc {proc.returncode}, {category}")
        return result
    try:
        if call["argv"][0] == "claude":
            parser = parse_claude_json
        elif "streaming-json" in call["argv"]:
            parser = parse_grok_stream
        else:
            parser = parse_grok_json
        result["parsed"] = parser(proc.stdout)
    except (ValueError, AttributeError) as exc:
        result.update(ok=False, error=f"unparseable output ({type(exc).__name__})")
    return result


def run_chatgpt(model: str | None) -> dict:
    """One tiny call through upstream's chatgpt provider (it handles its own sign-in)."""
    started = time.monotonic()
    try:
        from tradingagents.llm_clients import chatgpt_auth
        from tradingagents.llm_clients.factory import create_llm_client

        chosen = model or chatgpt_auth.list_models()[0][1]
        llm = create_llm_client("chatgpt", chosen).get_llm()
        reply = llm.invoke(PLAIN_PROMPT)
        meta = getattr(reply, "usage_metadata", None) or {}
        text = reply.content if isinstance(reply.content, str) else str(reply.content)
        return {
            "name": "chatgpt-provider", "ok": True, "model": chosen,
            "wall_ms": int((time.monotonic() - started) * 1000),
            "parsed": {"text": text[:80], "tokens": {k: _num(meta.get(k)) for k in
                       ("input_tokens", "output_tokens", "total_tokens")}},
        }
    except Exception as exc:  # report the class only: messages may carry account details
        return {"name": "chatgpt-provider", "ok": False,
                "wall_ms": int((time.monotonic() - started) * 1000), "error": type(exc).__name__}


def render(results: list[dict], plan_calls: list[dict], date: str) -> str:
    by_name = {r["name"]: r for r in results}
    ran_deny = by_name.get("grok-x-denylist-stream", {}).get("parsed", {}).get("x_tools_ran")
    lines = [
        f"# Subscription probe {date}", "",
        "## Working grok flags for the X fetch", "",
        "- Allowlist by x_* names (`--tools x_keyword_search,...`) and `--tools XSearch` do not "
        "work (see the 2026-10-25 probe; not rerun).",
        f"- `--disallowed-tools {X_DENYLIST_ARG}` with `--output-format streaming-json`: "
        f"{'WORKS, X search ran' if ran_deny else 'X search did NOT run'}. "
        "X search is a backend tool that a denylist leaves on; shell, file, web and agent "
        "tools are removed (rule 14).",
        "- Detect a run in `streaming-json`: a `tool_call` titled `X search:` plus a completed "
        "`tool_call_update` whose `rawOutput.name` is `x_keyword_search` (etc.). "
        "`--output-format json` shows no tool calls, so it cannot prove X ran.",
        "- `--tools \"\"` disables the X tools too (rule 13).", "",
        "## Calls", "",
        "| call | argv | wall ms | ok | tokens | X tools ran |", "|---|---|---|---|---|---|",
    ]
    argv_by_name = {c["name"]: c["argv"] for c in plan_calls}
    for r in results:
        argv = " ".join(a if a and " " not in a else repr(a) for a in argv_by_name.get(r["name"], []))
        argv = argv.replace("|", "\\|")
        parsed = r.get("parsed", {})
        if "tokens" in parsed:
            tokens = json.dumps(parsed["tokens"])
        elif parsed:
            tokens = (f"in {parsed['input_tokens']} / cache-create {parsed['cache_creation_tokens']}"
                      f" / cache-read {parsed['cache_read_tokens']} / out {parsed['output_tokens']}")
        else:
            tokens = "-"
        x = "yes" if parsed.get("x_tools_ran") else ("no" if r["name"].startswith("grok") else "n/a")
        ok = "yes" if r.get("ok") else f"no ({r.get('error', '?')})"
        lines.append(f"| {r['name']} | `{argv}` | {r.get('wall_ms')} | {ok} | {tokens} | {x} |")
    lines += ["", "## Notes", ""]
    for r in results:
        parsed = r.get("parsed", {})
        if r["name"].startswith("grok") and parsed:
            lines.append(f"- {r['name']}: top-level keys {parsed['top_level_keys']}, usage keys "
                         f"{parsed['usage_keys']}, X tool names seen outside text: "
                         f"{parsed['x_tools_seen']}, cost_usd {parsed['cost_usd']}, "
                         f"answer excerpt: {parsed['text'][:160]!r}")
        elif r["name"].startswith("claude") and parsed:
            lines.append(f"- {r['name']}: cost_usd {parsed['cost_usd']}, structured output "
                         f"{'present' if parsed['structured'] else 'absent'}")
        elif r["name"] == "chatgpt-provider":
            lines.append(f"- chatgpt-provider: model {r.get('model', '-')}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None, out_dir: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--live", action="store_true", help="make the real calls")
    parser.add_argument("--chatgpt-model", default=None)
    parser.add_argument("--suffix", default=None, help="write <date>-NAME.md instead of refusing")
    args = parser.parse_args(argv)
    if args.suffix is not None and not re.fullmatch(r"[A-Za-z0-9_-]+", args.suffix):
        parser.error("--suffix may contain only letters, digits, '_' and '-'")
    calls = plan()
    if not args.live:
        for call in calls:
            print(f"{call['name']}: {json.dumps(call['argv'])}")
        print("(dry run: pass --live to execute; <= 6 calls)")
        return 0
    date = dt.date.today().isoformat()
    out_dir = out_dir or Path(__file__).resolve().parent.parent / "docs" / "probes"
    out = out_dir / (f"{date}-{args.suffix}.md" if args.suffix else f"{date}.md")
    if out.exists():
        print(f"refusing to overwrite {out}: it already exists (use --suffix NAME)", file=sys.stderr)
        return 2
    results = []
    try:
        with tempfile.TemporaryDirectory() as cwd:
            for call in calls:
                results.append(run_chatgpt(args.chatgpt_model) if call["name"] == "chatgpt-provider"
                               else run_cli(call, cwd))
    except ProbeAbort as exc:
        print(f"probe aborted, nothing written: {exc}", file=sys.stderr)
        return 3
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(results, calls, date))
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
