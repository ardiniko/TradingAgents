"""T1.7: one real NVDA analysis on the three subscriptions (``-m integration``).

Run: ``uv run pytest -m integration tests/integration/test_live_smoke.py``

The real CLI entry runs in a child process with the default fork role map.
Results, cache and memory go to a tmp dir (``SMOKE_WORKDIR`` keeps them in a
directory of your choice). The probe file records only fixed categories, numbers,
the rating and a one-line thesis (MISTAKES #11, #19). Budget: ONE live run (MISTAKES #18).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

REPO = Path(__file__).resolve().parents[2]
TICKER = "NVDA"
TRADE_DATE = "2026-10-23"
ANALYSTS = "market,sentiment,news,fundamentals"
RUN_TIMEOUT = 60 * 60
PROBE = REPO / "docs" / "probes" / "2026-10-25-smoke-verified.md"
RATINGS = ("Buy", "Overweight", "Hold", "Underweight", "Sell")
ERROR_NAMES = ("ProviderAuthError", "ProviderRateLimited", "ProviderError", "RoleCapabilityError",
               "ChatGPTAuthError", "ChatGPTUnreachable", "TimeoutExpired", "ValidationError",
               "ConnectionError", "KeyError", "ValueError", "RuntimeError")


def child_env(workdir: Path) -> dict[str, str]:
    """The child's env: the tests' placeholder API keys and blanked settings are dropped."""
    env = {k: v for k, v in os.environ.items()
           if v != "placeholder" and not (k.startswith("TRADINGAGENTS_") and v == "")}
    env.update({
        "TRADINGAGENTS_FORK": "1",
        "TRADINGAGENTS_NO_UPDATE_CHECK": "1",
        "TRADINGAGENTS_OUTPUT_LANGUAGE": "English",
        # Every prompt value explicit (MISTAKES #20); the fork role map overrides per role.
        "TRADINGAGENTS_LLM_PROVIDER": "chatgpt",
        "TRADINGAGENTS_QUICK_THINK_LLM": "gpt-6-luna",
        "TRADINGAGENTS_DEEP_THINK_LLM": "gpt-6.1-sol",
        "TRADINGAGENTS_MAX_DEBATE_ROUNDS": "1",
        "TRADINGAGENTS_MAX_RISK_ROUNDS": "1",
        "TRADINGAGENTS_RESULTS_DIR": str(workdir / "results"),
        "TRADINGAGENTS_CACHE_DIR": str(workdir / "cache"),
        "TRADINGAGENTS_MEMORY_LOG_PATH": str(workdir / "memory" / "trading_memory.md"),
        "NO_COLOR": "1",
    })
    # A role-map override from the owner's shell would make this not the default map.
    for name in [k for k in env if k.startswith("TRADINGAGENTS_ROLE_")]:
        del env[name]
    return env


def error_categories(log: Path) -> list[str]:
    """Exception class names seen in the child's output; never any message text."""
    text = log.read_text(errors="replace") if log.exists() else ""
    return [name for name in ERROR_NAMES if name in text]


def final_decision(day_dir: Path) -> tuple[str | None, str | None]:
    """(rating, one-line thesis) from the saved report tree."""
    for path in sorted(day_dir.rglob("*.md")):
        text = path.read_text(errors="replace")
        rating = re.search(r"\*\*Rating\*\*:\s*\**\s*([A-Za-z]+)", text)
        if rating and rating.group(1).title() in RATINGS:
            summary = re.search(r"\*\*Executive Summary\*\*:\s*(.+)", text)
            thesis = summary.group(1).strip()[:200] if summary else None
            return rating.group(1).title(), thesis
    return None, None


def check_report_tree(results: Path) -> None:
    """``--save`` writes ``<results>/reports/NVDA_<timestamp>/`` with the tree and complete_report.*."""
    saved = sorted((results / "reports").glob(f"{TICKER}_*"))
    assert saved, "report tree missing"
    tree = saved[-1]
    assert (tree / "complete_report.md").is_file(), "complete_report.md missing"
    assert (tree / "complete_report.html").is_file(), "complete_report.html missing"
    assert len(list(tree.rglob("*.md"))) > 1, "report sections missing"


def write_probe(*, wall_s: float, rc: int | None, usage: dict | None, rating: str | None,
                thesis: str | None, errors: list[str], doctor: dict, notes: list[str]) -> None:
    lines = ["# Live smoke 2026-10-25 (T1.7)", "",
             f"- Ticker/date: {TICKER} {TRADE_DATE}; analysts {ANALYSTS}; debate rounds 1, risk rounds 1",
             "- Entry: real CLI (`--ticker --date --save --no-show --analysts`), `TRADINGAGENTS_FORK=1`, default role map",
             f"- Total wall time: {wall_s:.0f} s ({wall_s / 60:.1f} min)",
             f"- CLI return code: {rc}",
             "- Logins before the run: " + ", ".join(
                 f"{n}={'ok' if r['logged_in'] else 'missing'}" for n, r in doctor["subscriptions"].items()),
             f"- Final rating: {rating or 'none'}"]
    if thesis:
        lines.append(f"- Thesis (1 line): {thesis}")
    lines.append(f"- Errors (category only): {', '.join(errors) if errors else 'none'}")
    lines += [f"- {n}" for n in notes]
    if usage:
        roles = usage["roles"]
        lines += ["", "## Per role", "",
                  "| role | provider | model | calls | failures | in tokens | out tokens | wall ms | fallback_from |",
                  "|---|---|---|---|---|---|---|---|---|"]
        for role, e in sorted(roles.items()):
            lines.append(f"| {role} | {e['provider']} | {e['model']} | {e['calls']} | {e['failures']} | "
                         f"{e['input_tokens']} | {e['output_tokens']} | {e['wall_ms']} | {e['fallback_from'] or '-'} |")
        per: dict[str, dict[str, int]] = {}
        for e in roles.values():
            for provider, part in e["by_provider"].items():
                t = per.setdefault(provider, {"calls": 0, "failures": 0, "in": 0, "out": 0})
                t["calls"] += part["calls"]
                t["failures"] += part["failures"]
                t["in"] += part["input_tokens"]
                t["out"] += part["output_tokens"]
        lines += ["", "## Per provider", "", "| provider | calls | failures | in tokens | out tokens |",
                  "|---|---|---|---|---|"]
        for provider, t in sorted(per.items()):
            lines.append(f"| {provider} | {t['calls']} | {t['failures']} | {t['in']} | {t['out']} |")
        claude, grok = per.get("claude_code"), per.get("grok_build")
        lines += ["", f"- Claude (opus) tokens: {claude['in'] + claude['out'] if claude else 0} "
                      f"(in {claude['in'] if claude else 0}, out {claude['out'] if claude else 0})",
                  f"- Grok tokens: {grok['in'] + grok['out'] if grok else 0} "
                  f"(in {grok['in'] if grok else 0}, out {grok['out'] if grok else 0})",
                  f"- Total calls: {usage['totals']['calls']} (failures {usage['totals']['failures']})"]
    PROBE.parent.mkdir(parents=True, exist_ok=True)
    mode = "x" if not PROBE.exists() else "a"   # never overwrite; a rerun appends its own section
    with PROBE.open(mode, encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n" if mode == "x" else "\n\n---\n\n" + "\n".join(lines) + "\n")


def test_one_live_analysis_on_the_three_subscriptions(tmp_path_factory):
    from tradingagents.fork import doctor

    for name in [k for k, v in os.environ.items() if v == "placeholder"]:
        del os.environ[name]   # conftest's placeholders must not reach doctor or the child
    report = doctor.collect(live=False)
    missing = [n for n, r in report["subscriptions"].items() if not r["logged_in"]]
    if missing:
        pytest.skip(f"owner item: subscription login missing for {', '.join(missing)}")

    workdir = Path(os.environ.get("SMOKE_WORKDIR") or tmp_path_factory.mktemp("smoke"))
    workdir.mkdir(parents=True, exist_ok=True)
    log = workdir / "cli.log"
    argv = [sys.executable, "-c", "from cli.main import app; app()",
            "--ticker", TICKER, "--date", TRADE_DATE, "--save", "--no-show", "--analysts", ANALYSTS]
    started = time.monotonic()
    rc: int | None
    try:
        with log.open("w") as out:
            rc = subprocess.run(argv, cwd=REPO, env=child_env(workdir), stdin=subprocess.DEVNULL,
                                stdout=out, stderr=subprocess.STDOUT, timeout=RUN_TIMEOUT, check=False).returncode
    except subprocess.TimeoutExpired:
        rc = None
    wall = time.monotonic() - started

    day = workdir / "results" / TICKER / TRADE_DATE
    usage_file = day / "fork_usage.json"
    usage = json.loads(usage_file.read_text()) if usage_file.exists() else None
    rating, thesis = final_decision(day)
    errors = error_categories(log)
    if rc is None:
        errors.append("timeout")
    write_probe(wall_s=wall, rc=rc, usage=usage, rating=rating, thesis=thesis, errors=errors,
                doctor=report, notes=[])

    assert rc == 0, f"CLI failed (rc={rc}, categories={errors})"
    check_report_tree(workdir / "results")
    assert rating in RATINGS, "no final rating"
    assert usage, "fork_usage.json missing"
    roles = usage["roles"]
    providers = {e["provider"] for e in roles.values()}
    assert "chatgpt" in providers
    for role, provider in (("portfolio_manager", "claude_code"), ("sentiment_analyst", "grok_build")):
        entry = roles[role]
        assert entry["provider"] == provider or entry["fallback_from"] == provider, \
            f"{role}: ran on {entry['provider']}, fallback_from={entry['fallback_from']}"
