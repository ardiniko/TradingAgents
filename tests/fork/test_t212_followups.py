"""T2.12: phase 2 gate follow-ups (usage failures, billing-env prefixes, one grok version probe)."""

import pytest

from tradingagents.fork import profiles, scan, usage
from tradingagents.fork.providers import claude_args
from tradingagents.fork.sentiment import x_grok

BILLING = [
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL",
    "ANTHROPIC_BEDROCK_BASE_URL", "ANTHROPIC_CUSTOM_HEADERS", "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
]


@pytest.mark.unit
@pytest.mark.parametrize("status", ["unavailable", "rejected", "error"])
def test_non_ok_external_counts_as_failure_not_call(status):
    rec = usage.UsageRecorder()
    rec.record_external("x_fetch", "grok_build", "m", {"input_tokens": 5, "wall_ms": 7}, status, "x_not_run")
    snap = rec.snapshot()
    entry = snap["roles"]["x_fetch"]
    assert (entry["calls"], entry["failures"], entry["invocations"]) == (0, 1, 1)
    assert entry["by_provider"]["grok_build"]["failures"] == 1
    assert entry["input_tokens"] == 5 and entry["wall_ms"] == 7
    assert (snap["totals"]["calls"], snap["totals"]["failures"]) == (0, 1)


@pytest.mark.unit
def test_ok_external_still_counts_as_call():
    rec = usage.UsageRecorder()
    rec.record_external("x_fetch", "grok_build", "m", {}, "ok")
    rec.record_external("x_fetch", "grok_build", "m", {}, "unavailable", "x")
    entry = rec.snapshot()["roles"]["x_fetch"]
    assert (entry["calls"], entry["failures"], entry["invocations"]) == (1, 1, 2)


@pytest.mark.unit
@pytest.mark.parametrize("value", ["", "secret"])
@pytest.mark.parametrize("name", BILLING)
@pytest.mark.parametrize("scrub", [profiles.child_env, claude_args.scrub_env])
def test_billing_vars_dropped_subscription_vars_kept(name, value, scrub):
    base = {name: value, "CLAUDE_CODE_OAUTH_TOKEN": "tok", "CLAUDE_CONFIG_DIR": "/cfg", "PATH": "/bin"}
    env = scrub(base)
    assert name not in env
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "tok" and env["CLAUDE_CONFIG_DIR"] == "/cfg"
    assert env["PATH"] == "/bin"


@pytest.mark.unit
@pytest.mark.parametrize("value", ["", "secret"])
def test_child_env_still_drops_xai(value):
    assert "XAI_API_KEY" not in profiles.child_env({"XAI_API_KEY": value, "PATH": "/bin"})


@pytest.mark.unit
def test_scan_reuses_the_cached_x_grok_version_probe():
    assert scan._grok_version is x_grok._grok_version
