"""``tradingagents daily`` end to end with a fake CLI child: no models, no network (T3.5)."""

import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tradingagents.fork import daily, health, lock, paths, scan, store

pytestmark = pytest.mark.unit

# Monday 2026-10-26, 09:00 in New York.
MONDAY = datetime.fromisoformat("2026-10-26T13:00:00+00:00")
SATURDAY = datetime.fromisoformat("2026-10-24T15:00:00+00:00")
THANKSGIVING = datetime.fromisoformat("2026-11-26T15:00:00+00:00")

# What the CLI child does: record how it was started, then behave per FAKE_* env.
CHILD = r"""
import json, os, signal, subprocess, sys, time
sym, day, analysts = sys.argv[1:4]
rec = {"symbol": sym, "day": day, "analysts": analysts, "argv": sys.argv[4:], "cwd": os.getcwd(),
       "stdin_eof": sys.stdin.read() == "", "pgid_is_own": os.getpgid(0) == os.getpid(),
       "env": {k: v for k, v in os.environ.items() if k.startswith(("TRADINGAGENTS_", "XAI_", "ANTHROPIC_"))}}
with open(os.environ["FAKE_OUT"], "a") as fh:
    fh.write(json.dumps(rec) + "\n")
print("child log line for", sym)
if sym == os.environ.get("FAKE_FAIL", ""):
    sys.exit(2)
if sym == os.environ.get("FAKE_HANG", ""):
    gc = subprocess.Popen([sys.executable, "-c",
        "import signal,time;signal.signal(signal.SIGTERM, signal.SIG_IGN);time.sleep(300)"])
    open(os.environ["FAKE_GC"], "w").write(str(gc.pid))
    time.sleep(300)
from tradingagents.fork import store
conn = store.connect()
store.add_decision(conn, run_id=int(os.environ["TRADINGAGENTS_RUN_ID"]), ticker=sym, trade_date=day,
                   rating="Buy", thesis="thesis " + sym,
                   degraded_flags=["x_unavailable"] if sym == os.environ.get("FAKE_DEGRADE", "") else [])
"""

SCAN = {
    "generated_at": "2026-10-26T09:00:00", "date": "2026-10-26", "degraded": False, "reason": None,
    "degraded_reasons": {}, "ranking": "r", "top": 15, "analyses": [],
    "sources": {"apewisdom": {"status": "ok"}, "stocktwits": {"status": "not_used"}, "grok_x": {"status": "ok"}},
    "rows": [{"position": i, "symbol": s, "asset_class": "stock", "sources": ["apewisdom"], "mentions": 9,
              "mentions_24h_ago": 3, "mentions_delta": 6, "ape_rank": i, "x_rank": None, "score": 0.9 - i / 10,
              "narrative": "n"} for i, s in enumerate(["NVDA", "GME", "PLTR", "HOOD"], 1)],
}


def snap(grok_ok=True):
    sub = health.SubscriptionHealth
    return health.HealthSnapshot(taken_at="2026-10-26T13:00:00", overall_ok=grok_ok, subscriptions={
        "chatgpt": sub(ok=True, logged_in=True), "grok": sub(ok=grok_ok, logged_in=grok_ok)})


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Fake child, stubbed scan and health; returns a record of what happened."""
    out = tmp_path / "children.jsonl"
    monkeypatch.setenv("FAKE_OUT", str(out))
    monkeypatch.setenv("FAKE_GC", str(tmp_path / "grandchild.pid"))
    for name in ("FAKE_FAIL", "FAKE_HANG", "FAKE_DEGRADE", "TRADINGAGENTS_OUTPUT_LANGUAGE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("XAI_API_KEY", "")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    calls = {"health": 0, "scan": 0, "lock_free_at_health": None, "lock_held_at_scan": None}

    def fake_health(*a, **k):
        calls["health"] += 1
        try:
            with lock.run_lock():
                calls["lock_free_at_health"] = True
        except lock.AlreadyRunning:
            calls["lock_free_at_health"] = False
        return calls.get("snap") or snap()

    def fake_scan(**kw):
        calls["scan"] += 1
        try:
            with lock.run_lock():
                calls["lock_held_at_scan"] = False
        except lock.AlreadyRunning:
            calls["lock_held_at_scan"] = True
        return calls.get("scan_result") or json.loads(json.dumps(SCAN))

    monkeypatch.setattr(daily.health, "snapshot", fake_health)
    monkeypatch.setattr(daily.scan, "run_scan", fake_scan)
    monkeypatch.setattr(daily.scan, "analysis_argv",
                        lambda sym, day, analysts: [sys.executable, "-c", CHILD, sym, day, analysts,
                                                    "--ticker", sym, "--date", day, "--analysts", analysts])
    calls["children"] = lambda: [json.loads(line) for line in out.read_text().splitlines()] if out.exists() else []
    return calls


def write_watchlist(*symbols):
    path = paths.fork_home() / "watchlist.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("symbols = " + json.dumps(list(symbols)) + "\n")


def runs():
    conn = store.connect()
    try:
        return store.recent_runs(conn, 20, kind="daily")
    finally:
        conn.close()


def opts(**kw):
    return daily.Options(**{"timeout": 120, **kw})


# --- calendar -----------------------------------------------------------------------------

def test_calendar_open_weekday_saturday_and_holiday():
    assert daily.market_status(MONDAY).is_session
    assert daily.market_status(MONDAY).session_date.isoformat() == "2026-10-26"
    sat = daily.market_status(SATURDAY)
    assert not sat.is_session and sat.reason == "weekend" and sat.session_date.isoformat() == "2026-10-23"
    thanks = daily.market_status(THANKSGIVING)
    assert not thanks.is_session and thanks.reason == "holiday" and thanks.session_date.isoformat() == "2026-11-25"


def test_trade_date_is_the_new_york_date_not_utc():
    late = datetime.fromisoformat("2026-10-27T01:30:00+00:00")   # Mon 21:30 in New York
    assert daily.market_status(late).session_date.isoformat() == "2026-10-26"


def test_closed_market_exits_zero_and_does_nothing(env, capsys):
    write_watchlist("NVDA")
    assert daily.run(opts(), now=SATURDAY) == 0
    assert "market closed" in capsys.readouterr().out
    assert env["health"] == 0 and env["children"]() == [] and runs() == []
    assert daily.run(opts(), now=THANKSGIVING) == 0
    assert env["children"]() == []


def test_force_runs_on_a_closed_day_with_the_last_session_date(env):
    write_watchlist("NVDA")
    assert daily.run(opts(force=True, no_scan=True), now=SATURDAY) == 0
    assert env["children"]()[0]["day"] == "2026-10-23"


# --- watchlist ----------------------------------------------------------------------------

def test_missing_or_empty_watchlist_exits_zero_with_a_message(env, capsys):
    assert daily.run(opts(), now=MONDAY) == 0
    out = capsys.readouterr().out
    assert "watchlist is empty or missing" in out
    write_watchlist()
    assert daily.run(opts(), now=MONDAY) == 0
    assert env["health"] == 0 and runs() == []


# --- the run ------------------------------------------------------------------------------

def test_full_run_order_run_rows_children_digest(env, monkeypatch):
    monkeypatch.setenv("FAKE_FAIL", "TSLA")
    monkeypatch.setenv("FAKE_DEGRADE", "BTC-USD")
    write_watchlist("NVDA", "BTC-USD", "TSLA")
    assert daily.run(opts(trigger="timer"), now=MONDAY) == 0   # degraded still exits 0

    assert env["health"] == 1 and env["lock_free_at_health"] is True    # snapshot before the lock
    assert env["scan"] == 1 and env["lock_held_at_scan"] is True        # scan under it
    [run] = runs()
    assert (run.kind, run.trigger, run.status) == ("daily", "timer", "degraded")
    assert [t["symbol"] for t in run.notes["tickers"]] == ["NVDA", "BTC-USD", "TSLA"]
    assert [t["status"] for t in run.notes["tickers"]] == ["ok", "degraded", "failed"]

    kids = env["children"]()
    assert [k["symbol"] for k in kids] == ["NVDA", "BTC-USD", "TSLA"]          # in sequence, in order
    nvda, btc, _ = kids
    assert nvda["analysts"] == "market,social,news,fundamentals" and btc["analysts"] == "market,social,news"
    assert nvda["day"] == "2026-10-26" and btc["day"] == "2026-10-26"          # crypto uses the NY date too
    assert nvda["stdin_eof"] is True                                            # stdin closed: nothing to prompt
    assert nvda["pgid_is_own"] is True                                          # own session / process group
    assert Path(nvda["cwd"]).resolve() == scan.REPO_ROOT                        # repo root, not the caller's cwd
    e = nvda["env"]
    assert e["TRADINGAGENTS_RUN_ID"] == str(run.id) and e["TRADINGAGENTS_RUN_TRIGGER"] == "timer"
    assert e["TRADINGAGENTS_NO_UPDATE_CHECK"] == "1" and e["TRADINGAGENTS_OUTPUT_LANGUAGE"] == "English"
    assert (e["TRADINGAGENTS_MAX_DEBATE_ROUNDS"], e["TRADINGAGENTS_MAX_RISK_ROUNDS"],
            e["TRADINGAGENTS_MAX_TOOL_ROUNDS"]) == ("1", "1", "8")                # lean by default
    assert "XAI_API_KEY" not in e and "ANTHROPIC_API_KEY" not in e              # billing vars scrubbed
    assert nvda["argv"] == ["--ticker", "NVDA", "--date", "2026-10-26", "--analysts", nvda["analysts"]]

    conn = store.connect()
    detail = store.run_detail(conn, run.id)
    assert len(detail.decisions) == 2 and len(detail.scans) == 1 and len(detail.digests) == 1
    home = paths.fork_home()
    log = home / "logs" / "daily-2026-10-26" / "NVDA.log"
    assert "child log line for NVDA" in log.read_text()
    assert (home / "digests" / "2026-10-26.md").exists() and (home / "digests" / "2026-10-26.html").exists()
    assert "TSLA" in (home / "digests" / "2026-10-26.md").read_text()
    conn.close()


def test_owner_language_is_passed_on_and_full_profile_overrides(env, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_OUTPUT_LANGUAGE", "Turkish")
    write_watchlist("SPY")
    assert daily.run(opts(profile="full", no_scan=True), now=MONDAY) == 0
    e = env["children"]()[0]["env"]
    assert e["TRADINGAGENTS_OUTPUT_LANGUAGE"] == "Turkish" and e["TRADINGAGENTS_MAX_TOOL_ROUNDS"] == "20"
    assert env["scan"] == 0                                                     # --no-scan
    assert runs()[0].notes["scan"] == "skipped" and runs()[0].status == "ok"


def test_default_trigger_is_cli(env):
    write_watchlist("SPY")
    daily.run(opts(no_scan=True), now=MONDAY)
    assert runs()[0].trigger == "cli"


def test_all_tickers_failing_fails_the_run(env, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_FAIL", "SPY")
    write_watchlist("SPY")
    assert daily.run(opts(no_scan=True), now=MONDAY) == 1
    [run] = runs()
    assert run.status == "failed" and run.error_category == "all_failed"
    assert "daily failed" in capsys.readouterr().out


def test_one_failure_does_not_stop_the_rest(env, monkeypatch):
    monkeypatch.setenv("FAKE_FAIL", "SPY")
    write_watchlist("SPY", "QQQ")
    assert daily.run(opts(no_scan=True), now=MONDAY) == 0
    assert [k["symbol"] for k in env["children"]()] == ["SPY", "QQQ"]
    assert runs()[0].status == "degraded"


def test_grok_down_degrades_an_otherwise_clean_run(env):
    env["snap"] = snap(grok_ok=False)
    write_watchlist("SPY")
    assert daily.run(opts(no_scan=True), now=MONDAY) == 0
    assert runs()[0].status == "degraded"


def test_degraded_scan_grok_degrades_the_run(env):
    result = json.loads(json.dumps(SCAN))
    result.update(degraded=True, degraded_reasons={"grok_x": "x_not_run"})
    env["scan_result"] = result
    write_watchlist("SPY")
    daily.run(opts(), now=MONDAY)
    assert runs()[0].status == "degraded"


def test_scan_crash_degrades_but_tickers_still_run(env, monkeypatch):
    def boom(**kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(daily.scan, "run_scan", boom)
    write_watchlist("SPY")
    assert daily.run(opts(), now=MONDAY) == 0
    [run] = runs()
    assert run.status == "degraded" and run.notes["scan"] == "failed" and len(env["children"]()) == 1


def test_second_instance_exits_3(env, capsys):
    write_watchlist("SPY")
    with lock.run_lock():
        assert daily.run(opts(), now=MONDAY) == 3
    assert "already running" in capsys.readouterr().err
    assert env["health"] == 1 and env["children"]() == [] and runs() == []   # snapshot was taken first


def test_lock_is_released_afterwards(env):
    write_watchlist("SPY")
    daily.run(opts(no_scan=True), now=MONDAY)
    with lock.run_lock():
        pass


def test_analyze_top_adds_scan_symbols_not_on_the_watchlist(env):
    write_watchlist("NVDA")
    assert daily.run(opts(analyze_top=2), now=MONDAY) == 0
    assert [k["symbol"] for k in env["children"]()] == ["NVDA", "GME", "PLTR"]   # NVDA is on the list
    tickers = runs()[0].notes["tickers"]
    assert [t["source"] for t in tickers] == ["watchlist", "scan", "scan"]
    assert env["children"]()[1]["env"]["TRADINGAGENTS_RUN_ID"] == str(runs()[0].id)


def test_analyze_top_skips_unknown_asset_class(env, monkeypatch):
    result = json.loads(json.dumps(SCAN))
    result["rows"] = [{**result["rows"][0], "symbol": "ZEC", "sources": ["grok_x"]},
                      {**result["rows"][1], "symbol": "GME"}]
    env["scan_result"] = result
    monkeypatch.setattr(daily.scan.asset_class, "classify", lambda s: "unknown")
    write_watchlist("SPY")
    daily.run(opts(analyze_top=1), now=MONDAY)
    assert [k["symbol"] for k in env["children"]()] == ["SPY", "GME"]


# --- children: stdin, timeout, process groups, the lock ----------------------------------------

def test_child_with_stdin_closed_never_prompts_or_hangs(env, tmp_path):
    """A child that reads stdin (as an interactive prompt would) sees EOF at once."""
    log = tmp_path / "x.log"
    started = time.monotonic()
    out = daily.run_child("SPY", "2026-10-26", "market", env=os.environ.copy(), log_path=log, timeout=60)
    assert out["status"] in ("ok", "failed") and time.monotonic() - started < 30
    assert env["children"]()[0]["stdin_eof"] is True


def _alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except OSError:
        return False
    return state != "Z"


def test_timeout_kills_the_whole_process_group_and_the_run_continues(env, monkeypatch, tmp_path):
    monkeypatch.setenv("FAKE_HANG", "SPY")
    write_watchlist("SPY", "QQQ")
    real = daily.run_child
    monkeypatch.setattr(daily, "run_child", lambda *a, **k: real(*a, **{**k, "grace": 1}))
    assert daily.run(opts(no_scan=True, timeout=2), now=MONDAY) == 0
    [run] = runs()
    assert [t["status"] for t in run.notes["tickers"]] == ["timeout", "ok"]
    pid = int((tmp_path / "grandchild.pid").read_text())
    deadline = time.monotonic() + 5
    while _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not _alive(pid)   # the SIGTERM-ignoring grandchild was SIGKILLed with the group


def test_timeout_status_token(env, monkeypatch, tmp_path):
    monkeypatch.setenv("FAKE_HANG", "SPY")
    out = daily.run_child("SPY", "2026-10-26", "market", env=os.environ.copy(), log_path=tmp_path / "t.log",
                          timeout=1, grace=1)
    assert out["status"] == "timeout" and out["returncode"] is None


def test_scan_analysis_runner_uses_group_cwd_and_run_env(monkeypatch):
    seen = {}

    class FakePopen:
        def __init__(self, argv, **kw):
            seen.update(kw)

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(scan.subprocess, "Popen", FakePopen)
    monkeypatch.setenv("TRADINGAGENTS_RUN_ID", "5")
    assert scan.run_analysis_subprocess("GME", "2026-10-26", "market")["status"] == "ok"
    assert seen["start_new_session"] is True and seen["cwd"] == scan.REPO_ROOT
    assert seen["stdin"] == scan.subprocess.DEVNULL
    assert seen["env"]["TRADINGAGENTS_RUN_ID"] == "5" and seen["env"]["TRADINGAGENTS_OUTPUT_LANGUAGE"]
    assert seen["env"]["TRADINGAGENTS_NO_UPDATE_CHECK"] == "1"


def test_the_analysis_cli_path_never_takes_the_run_lock():
    """A child that took the parent's lock would exit 3: only fork/cli.py and daily/scan hold it."""
    root = scan.REPO_ROOT
    for folder in ("cli", "tradingagents/agents", "tradingagents/graph", "tradingagents/dataflows"):
        for path in (root / folder).rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            assert "run_lock" not in text and "fork.lock" not in text, path
    # and the fork recorder / graph hook the analysis uses
    assert "run_lock" not in (root / "tradingagents/fork/recorder.py").read_text()


def test_the_lock_descriptor_is_not_inherited_by_children(env, tmp_path):
    seen = tmp_path / "fds"
    code = ("import os,sys;"
            "open(sys.argv[1],'w').write(','.join(str(os.readlink(f'/proc/self/fd/{n}')) for n in os.listdir('/proc/self/fd')))")
    with lock.run_lock() as path:
        scan.run_group([sys.executable, "-c", code, str(seen)], env=os.environ.copy(), timeout=30)
    assert str(path) not in seen.read_text()


# --- dry run and CLI ----------------------------------------------------------------------

def test_dry_run_prints_the_plan_and_runs_nothing(env, capsys, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_OUTPUT_LANGUAGE", "SecretLanguageValue")
    write_watchlist("NVDA", "BTC-USD")
    assert daily.run(opts(dry_run=True, analyze_top=2), now=SATURDAY) == 0
    out = capsys.readouterr().out
    assert "2026-10-23" in out and "closed (weekend)" in out and "profile: lean" in out
    assert "NVDA  --analysts market,social,news,fundamentals" in out
    assert "BTC-USD  --analysts market,social,news" in out
    assert "TRADINGAGENTS_RUN_ID" in out and "TRADINGAGENTS_MAX_TOOL_ROUNDS" in out
    assert "SecretLanguageValue" not in out and "=8" not in out and "sk-test" not in out
    assert env["health"] == 0 and env["scan"] == 0 and env["children"]() == [] and runs() == []
    assert not (paths.fork_home() / "run.lock").exists()


def test_cli_daily_is_registered_and_validates_choices(env):
    from cli.main import app

    runner = CliRunner()
    assert "daily" in runner.invoke(app, ["--help"]).output
    res = runner.invoke(app, ["daily", "--help"])
    for flag in ("--force", "--profile", "--no-scan", "--analyze-top", "--trigger", "--dry-run"):
        assert flag in res.output
    assert runner.invoke(app, ["daily", "--profile", "turbo"]).exit_code == 2
    assert runner.invoke(app, ["daily", "--trigger", "web"]).exit_code == 2


def test_cli_daily_dry_run_exit_zero(env):
    from cli.main import app

    write_watchlist("SPY")
    res = CliRunner().invoke(app, ["daily", "--dry-run", "--force"])
    assert res.exit_code == 0 and "SPY" in res.output


def test_cli_daily_exit_codes(env, monkeypatch):
    from cli.main import app

    monkeypatch.setattr(daily, "market_status", lambda now=None: daily.Market(MONDAY.date(), True))
    write_watchlist("SPY")
    with lock.run_lock():
        assert CliRunner().invoke(app, ["daily", "--no-scan"]).exit_code == 3
    monkeypatch.setenv("FAKE_FAIL", "SPY")
    assert CliRunner().invoke(app, ["daily", "--no-scan", "--trigger", "timer"]).exit_code == 1
