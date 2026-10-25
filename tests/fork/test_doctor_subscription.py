"""T1.11: subscription vs API-billed login, registry grok live check, CLI version pin."""

import json
from pathlib import Path

import pytest

from tradingagents.fork import doctor as d

FIXTURES = Path(__file__).parent / "fakes" / "fixtures"


@pytest.fixture(autouse=True)
def no_real_cli_client(monkeypatch):
    from tradingagents.fork.providers import registry

    def blocked(*a, **k):
        raise AssertionError("doctor test built a real CLI client; stub live_calls")

    monkeypatch.setattr(registry, "create_registered_client", blocked)


def test_guard_blocks_unstubbed_registry_live():
    statuses = {"grok": d.Status(cli_path="/usr/bin/grok", logged_in=True)}
    d.live_checks(statuses)   # no stub: the guard raises inside, live_checks reports failure
    assert statuses["grok"].live == "failed"


def which(name):
    return f"/usr/bin/{name}"


def fixture(name):
    return (FIXTURES / name).read_text()


def claude_with(body, version="2.1.310 (Claude Code)"):
    def runner(argv, timeout):
        if argv[1:] == ["--version"]:
            return 0, version, ""
        return 0, body, ""

    return runner


def probe(body):
    return d.probe_claude(claude_with(body), which)


def test_subscription_fixture_ok():
    status = probe(fixture("claude_auth_subscription.json"))
    assert status.logged_in and status.error_category is None


def test_api_key_style_is_not_subscription():
    status = probe(fixture("claude_auth_api_key.json"))
    assert not status.logged_in and status.error_category == "not_subscription"


def test_third_party_provider_is_not_subscription():
    status = probe(fixture("claude_auth_bedrock.json"))
    assert not status.logged_in and status.error_category == "not_subscription"


def test_missing_keys_not_subscription():
    for body in ({"loggedIn": True}, {"loggedIn": True, "authMethod": "claude.ai"},
                 {"loggedIn": True, "apiProvider": "firstParty"}):
        status = probe(json.dumps(body))
        assert not status.logged_in and status.error_category == "not_subscription"


def test_logged_out_stays_not_logged_in():
    status = probe(json.dumps({"loggedIn": False, "authMethod": "api_key"}))
    assert not status.logged_in and status.error_category == "not_logged_in"


def test_subscription_type_is_ignored():
    body = json.loads(fixture("claude_auth_subscription.json"))
    body["subscriptionType"] = None
    assert probe(json.dumps(body)).logged_in


def test_observed_auth_methods_constant():
    assert set(d.SUBSCRIPTION_AUTH_METHODS) == {"claude.ai"}
    assert d.SUBSCRIPTION_API_PROVIDER == "firstParty"


def test_grok_live_goes_through_registry(monkeypatch):
    seen = []
    monkeypatch.setattr(d, "_registry_live",
                        lambda provider, model: lambda: seen.append((provider, model)))

    def no_bare_run(argv, timeout):
        raise AssertionError("bare grok -p must not be used")

    statuses = {"grok": d.Status(cli_path="/usr/bin/grok", logged_in=True)}
    d.live_checks(statuses, no_bare_run)
    from tradingagents.fork.roles import GROK_MODEL

    assert seen == [("grok_build", GROK_MODEL)]
    assert statuses["grok"].live == "ok"


def test_grok_live_failure_is_category_only():
    def fail():
        raise RuntimeError("secret me@example.com")

    statuses = {"grok": d.Status(cli_path="/usr/bin/grok", logged_in=True)}
    d.live_checks(statuses, calls={"grok": fail, "chatgpt": lambda: None, "claude": lambda: None})
    assert statuses["grok"].live == "failed"


# --- version pin -----------------------------------------------------------------------

def statuses(claude, grok):
    return {"claude": d.Status(cli_path="/usr/bin/claude", version=claude),
            "grok": d.Status(cli_path="/usr/bin/grok", version=grok)}


def test_pinned_constants():
    assert d.TESTED_CLAUDE_VERSION == "2.1.310" and d.TESTED_GROK_VERSION == "1.0.70"


def test_equal_versions_no_warning():
    assert d.version_warnings(statuses("2.1.310", "1.0.70")) == []


def test_different_version_warns_name_and_version_only():
    warnings = d.version_warnings(statuses("2.1.311", "1.0.70"))
    assert warnings == [{"category": "untested_cli_version", "name": "claude", "version": "2.1.311"}]


def test_unparsable_version_warns_unknown():
    warnings = d.version_warnings(statuses("2.1.310", None))
    assert warnings == [{"category": "untested_cli_version", "name": "grok", "version": "unknown"}]


def test_missing_cli_no_warning():
    assert d.version_warnings({"claude": d.Status(error_category="cli_missing")}) == []


def test_collect_warns_but_ok_unaffected_and_renders():
    def runner(argv, timeout):
        if argv[1:] == ["--version"]:
            return 0, "9.9.9", ""
        if argv[1:] == ["auth", "status", "--json"]:
            return 0, fixture("claude_auth_subscription.json"), ""
        return 0, "", "You are logged in with grok.com."

    report = d.collect(runner=runner, which=which, environ={"GROK_HOME": "/nonexistent"},
                       chatgpt=lambda: d.Status(logged_in=True))
    assert report["ok"] is True
    found = [w for w in report["warnings"] if w["category"] == "untested_cli_version"]
    assert {w["name"] for w in found} == {"claude", "grok"}
    text = d.render(report)
    assert "untested_cli_version" in text and "9.9.9" in text
