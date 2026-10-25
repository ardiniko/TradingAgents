"""T1.5: `tradingagents doctor` probes, redaction, JSON, exit codes, live stubs."""

import builtins
import json
import os
from datetime import UTC, datetime

import pytest
from typer.testing import CliRunner

from tradingagents.fork import doctor as d

REAL_COLLECT = d.collect


@pytest.fixture(autouse=True)
def no_real_cli_client(monkeypatch):
    """Guard: no doctor test may build a real provider client unless it stubs the live call."""
    from tradingagents.fork.providers import registry

    def blocked(*a, **k):
        raise AssertionError("doctor test built a real CLI client; stub live_calls")

    monkeypatch.setattr(registry, "create_registered_client", blocked)
SECRETS = "me@example.com eyJhbGciOiJIUzI1NiJ9.payload.sig sk-abcdefghijklmnop1234 org-Secret"
LOGGED_IN = "You are logged in with grok.com.\n\nDefault model: grok-4.7\n"


def make_runner(table):
    """table: argv-tail tuple -> (rc, out, err); records calls."""
    calls = []

    def runner(argv, timeout):
        calls.append(list(argv))
        for tail, result in table.items():
            if tuple(argv[1:]) == tail:
                return result
        return 1, "", SECRETS

    runner.calls = calls
    return runner


def which(name):
    return f"/usr/bin/{name}"


def claude_runner(logged_in=True):
    body = json.dumps({"loggedIn": logged_in, "email": "me@example.com", "orgName": "org-Secret",
                       "authMethod": "claude.ai", "apiProvider": "firstParty"})
    return make_runner({("--version",): (0, "2.1.310 (Claude Code)\n", ""),
                        ("auth", "status", "--json"): (0 if logged_in else 1, body, SECRETS)})


def grok_runner(logged_in=True):
    return make_runner({("--version",): (0, "grok 1.0.70 (abc) [stable]\n", ""),
                        ("models",): (0, "", LOGGED_IN) if logged_in else (1, SECRETS, SECRETS)})


def test_claude_logged_in_and_out():
    ok = d.probe_claude(claude_runner(True), which)
    assert (ok.cli_path, ok.version, ok.logged_in, ok.error_category) == ("/usr/bin/claude", "2.1.310", True, None)
    out = d.probe_claude(claude_runner(False), which)
    assert not out.logged_in and out.error_category == "not_logged_in"


def test_claude_uses_auth_status_json():
    runner = claude_runner()
    d.probe_claude(runner, which)
    assert ["/usr/bin/claude", "auth", "status", "--json"] in runner.calls


def test_cli_missing():
    status = d.probe_claude(claude_runner(), lambda name: None)
    assert (status.cli_path, status.logged_in, status.error_category) == (None, False, "cli_missing")


def test_grok_login_and_expiry_from_stat_only(tmp_path, monkeypatch):
    auth = tmp_path / "auth.json"
    auth.write_text("SECRET-TOKEN")
    os.utime(auth, (1_800_000_000, 1_800_000_000))   # 2027-01-15
    opened = []
    real_open = builtins.open
    monkeypatch.setattr(builtins, "open", lambda f, *a, **k: (opened.append(str(f)), real_open(f, *a, **k))[1])
    status = d.probe_grok(grok_runner(), which, {"GROK_HOME": str(tmp_path)},
                          now=lambda: datetime(2027, 1, 1, tzinfo=UTC))
    assert status.logged_in and status.version == "1.0.70"
    assert status.expires_at == "2027-01-22T08:00:00+00:00"
    assert not [p for p in opened if p.endswith("auth.json")]


def test_grok_expiry_never_reads_file(tmp_path, monkeypatch):
    auth = tmp_path / "auth.json"
    auth.write_text("x")
    monkeypatch.setattr(builtins, "open", lambda *a, **k: pytest.fail("open() called"))
    monkeypatch.setattr(type(auth), "read_text", lambda *a, **k: pytest.fail("read_text called"))
    assert d.grok_expiry(auth) is not None


def test_grok_default_path_and_missing_file(tmp_path):
    assert d.grok_auth_path({}).parts[-2:] == (".grok", "auth.json")
    assert d.grok_expiry(tmp_path / "nope.json") is None


def test_grok_not_logged_in_and_expired(tmp_path):
    out = d.probe_grok(grok_runner(False), which, {"GROK_HOME": str(tmp_path)})
    assert not out.logged_in and out.error_category == "not_logged_in"
    auth = tmp_path / "auth.json"
    auth.write_text("x")
    os.utime(auth, (1_000_000_000, 1_000_000_000))
    old = d.probe_grok(grok_runner(), which, {"GROK_HOME": str(tmp_path)})
    assert not old.logged_in and old.error_category == "expired"


def test_grok_api_key_is_not_a_subscription_login():
    runner = make_runner({("--version",): (0, "grok 1.0.70", ""),
                          ("models",): (0, "You are using XAI_API_KEY.\n", "")})
    status = d.probe_grok(runner, which, {"GROK_HOME": "/nonexistent"})
    assert not status.logged_in and status.error_category == "api_key_in_use"


def test_chatgpt_states():
    assert d.probe_chatgpt(lambda: None, lambda: "t").error_category == "not_logged_in"
    ok = d.probe_chatgpt(lambda: "me@example.com", lambda: "tok")
    assert ok.logged_in and ok.error_category is None and ok.cli_path is None
    from tradingagents.llm_clients import chatgpt_auth

    def boom():
        raise chatgpt_auth.ChatGPTAuthError(SECRETS)

    def busy():
        raise chatgpt_auth.ChatGPTUnreachable(SECRETS)

    assert d.probe_chatgpt(lambda: "x", boom).error_category == "refresh_failed"
    unreachable = d.probe_chatgpt(lambda: "x", busy)
    assert unreachable.logged_in and unreachable.error_category == "unreachable"


def collect(live=False, claude=True, grok=True, chatgpt_ok=True, **kw):
    runner_c, runner_g = claude_runner(claude), grok_runner(grok)

    def runner(argv, timeout):
        if "-p" in argv:
            return 0, "OK", ""
        return (runner_c if argv[0].endswith("claude") else runner_g)(argv, timeout)

    runner.calls = runner_c.calls + runner_g.calls
    return REAL_COLLECT(live=live, runner=runner, which=which, environ={"GROK_HOME": "/nonexistent"},
                     chatgpt=lambda: d.Status(logged_in=chatgpt_ok, error_category=None if chatgpt_ok else "not_logged_in"),
                     **kw)


def test_report_shape_and_ok():
    report = collect()
    assert report["ok"] is True
    assert set(report["subscriptions"]) == {"chatgpt", "claude", "grok"}
    for row in report["subscriptions"].values():
        assert set(row) == {"cli_path", "version", "logged_in", "expires_at", "error_category"}


def test_output_has_no_secrets_even_when_everything_fails():
    report = collect(claude=False, grok=False, chatgpt_ok=False)
    for text in (d.render(report), json.dumps(report)):
        for needle in ("@", "eyJ", "sk-", "org-Secret", "payload"):
            assert needle not in text


def invoke(args, monkeypatch, report):
    from cli.main import app

    monkeypatch.setattr(d, "collect", lambda live=False, **kw: report)
    return CliRunner().invoke(app, ["doctor", *args])


def test_cli_exit_codes_and_text(monkeypatch):
    good = invoke([], monkeypatch, collect())
    assert good.exit_code == 0 and "overall: OK" in good.output and "grok" in good.output
    bad = invoke([], monkeypatch, collect(grok=False))
    assert bad.exit_code == 1 and "not_logged_in" in bad.output


def test_cli_json(monkeypatch):
    result = invoke(["--json"], monkeypatch, collect())
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["ok"] is True and data["subscriptions"]["claude"]["version"] == "2.1.310"
    assert invoke(["--json"], monkeypatch, collect(claude=False)).exit_code == 1


def test_doctor_listed_in_help():
    from cli.main import app

    assert "doctor" in CliRunner().invoke(app, ["--help"]).output


def test_live_checks_stubbed():
    called = []
    report = collect(live=True, live_calls={"chatgpt": lambda: called.append("chatgpt"),
                                            "claude": lambda: called.append("claude"),
                                            "grok": lambda: called.append("grok")})
    assert called == ["chatgpt", "claude", "grok"]
    assert {r["live"] for r in report["subscriptions"].values()} == {"ok"}
    assert report["ok"] is True


def test_live_failure_and_skips_do_not_leak():
    def fail():
        raise RuntimeError(SECRETS)

    report = collect(live=True, chatgpt_ok=False,
                     live_calls={"claude": fail, "chatgpt": fail, "grok": lambda: None})
    rows = report["subscriptions"]
    assert rows["claude"]["live"] == "failed" and rows["chatgpt"]["live"] == "skipped: not logged in"
    assert report["ok"] is False
    assert "@" not in d.render(report) + json.dumps(report)


def test_live_not_installed_is_skipped_note():
    def missing():
        raise NotImplementedError

    report = collect(live=True, live_calls={"claude": missing, "chatgpt": lambda: None,
                                            "grok": lambda: None})
    assert report["subscriptions"]["claude"]["live"] == "skipped: client not installed"
    assert report["ok"] is True


def test_grok_live_goes_through_registry_grok_build(monkeypatch):
    seen = []
    monkeypatch.setattr(d, "_registry_live", lambda p, m: lambda: seen.append((p, m)))
    statuses = {"grok": d.Status(cli_path="/usr/bin/grok", logged_in=True)}
    d.live_checks(statuses)
    assert statuses["grok"].live == "ok" and seen[-1][0] == "grok_build"
