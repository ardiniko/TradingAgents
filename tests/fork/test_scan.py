"""T2.5: `tradingagents scan` against ApeWisdom fixtures and the fake grok CLI (offline)."""

import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tradingagents.fork import lock, scan
from tradingagents.fork.doctor import TESTED_GROK_VERSION
from tradingagents.fork.sentiment import apewisdom, x_grok

FIX = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 10, 25, 14, 7, 33)


def _load(name):
    return json.loads((FIX / name).read_text())


@pytest.fixture
def ape(monkeypatch):
    """ApeWisdom served from fixtures; ``ape.down()`` makes it fail."""
    state = {"down": False}
    apewisdom.clear_cache()

    def fake_get_json(url):
        if state["down"]:
            raise apewisdom._Failure("network_error")
        return _load("scan_ape_crypto.json" if "all-crypto" in url else "scan_ape_stocks.json")

    monkeypatch.setattr(apewisdom, "_get_json", fake_get_json)
    state_api = type("Ape", (), {"down": staticmethod(lambda: state.update(down=True))})
    yield state_api
    apewisdom.clear_cache()


@pytest.fixture
def grok(monkeypatch, tmp_path):
    home = tmp_path / "forkhome"
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("TRADINGAGENTS_FORK_HOME", str(home))
    monkeypatch.setenv("FAKE_CLI_LOG", str(log))
    monkeypatch.setenv("FAKE_CLI_VERSION", TESTED_GROK_VERSION)
    # T2.12: scan shares x_grok's inode-keyed version cache; the shared fake binary is one key.
    monkeypatch.setattr(x_grok, "_VERSION_CACHE", {})

    def use(script="scan_grok_ok", version=None):
        monkeypatch.setenv("FAKE_CLI_SCRIPT", str(FIX / f"{script}.json") if script.startswith("scan_") else script)
        if version is not None:
            monkeypatch.setenv("FAKE_CLI_VERSION", version)

    def calls():
        rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return [r for r in rows if "--version" not in r["argv"]]

    use.calls = calls
    use.home = home
    use()
    return use


# --- ranking --------------------------------------------------------------------------------

@pytest.mark.unit
def test_ranking_merges_sources_by_normalised_delta(ape, grok):
    result = scan.run_scan(top=15, now=NOW)
    rows = result["rows"]
    order = [r["symbol"] for r in rows]
    assert order[:5] == ["PLTR", "BTC-USD", "GME", "NEWCO", "DOGE-USD"]
    assert set(order[5:7]) == {"BRK-B", "TSLA"}
    by = {r["symbol"]: r for r in rows}
    # PLTR: ape (40-10)/(10+10) clamps to 1, x rank 1 -> 0.6*1 + 0.4*1
    assert by["PLTR"]["score"] == pytest.approx(1.0)
    assert by["PLTR"]["sources"] == ["apewisdom", "grok_x"]
    assert by["PLTR"]["mentions"] == 40 and by["PLTR"]["mentions_24h_ago"] == 10
    assert by["PLTR"]["mentions_delta"] == 30 and by["PLTR"]["x_rank"] == 1
    # BTC: ape 30/40 = 0.75, x rank 2 of max(N,10)=10 -> 0.9
    assert by["BTC-USD"]["score"] == pytest.approx(0.6 * 0.75 + 0.4 * 0.9)
    assert by["BTC-USD"]["asset_class"] == "crypto"
    # null mentions_24h_ago counts as 0
    assert by["NEWCO"]["mentions_delta"] == 15 and by["NEWCO"]["score"] == pytest.approx(0.6)
    # X-only symbol still ranks, ape side is zero
    assert by["TSLA"]["sources"] == ["grok_x"] and by["TSLA"]["score"] == pytest.approx(0.4 * 0.8)
    # falling mentions rank below rising ones
    assert order.index("AAPL") > order.index("NVDA")
    # noise floor and unsafe tickers never appear
    assert "TINY" not in by and not any("BAD" in s for s in order)
    assert "BRK-B" in by  # class shares map to the Yahoo form
    assert not result["degraded"] and result["reason"] is None


@pytest.mark.unit
def test_top_n_limits_rows_and_documents_formula(ape, grok):
    result = scan.run_scan(top=3, now=NOW)
    assert len(result["rows"]) == 3
    assert "0.6*ape + 0.4*x" in result["ranking"]
    assert result["sources"]["stocktwits"]["status"] == "not_used"
    assert result["sources"]["stocktwits"]["reason"] == "cloudflare_blocked"


@pytest.mark.unit
def test_narratives_are_cleaned_capped_and_escaped_in_markdown(ape, grok):
    result = scan.run_scan(top=15, now=NOW)
    by = {r["symbol"]: r for r in result["rows"]}
    assert len(by["BTC-USD"]["narrative"]) <= 140
    assert "\n" not in by["BTC-USD"]["narrative"]
    md = scan.render_markdown(result)
    assert "<script>" not in md
    assert "&lt;script&gt;" in md
    assert "\\|" in md and "\\*bold\\*" in md
    # every table row keeps the same number of unescaped pipes
    pipes = {line.replace("\\|", "").count("|") for line in md.splitlines() if line.startswith("| ")}
    assert len(pipes) == 1


# --- grok safety envelope -------------------------------------------------------------------

@pytest.mark.unit
def test_grok_call_uses_the_x_safety_envelope(ape, grok, monkeypatch):
    monkeypatch.setenv("XAI_API_KEY", "")
    scan.run_scan(now=NOW)
    (call,) = grok.calls()
    argv = call["argv"]
    assert "--disallowed-tools" in argv and "run_terminal_cmd" in argv[argv.index("--disallowed-tools") + 1]
    assert argv[argv.index("--max-turns") + 1] == "6"
    for banned in ("--always-approve", "-p", "--tools", "--permission-mode"):
        assert banned not in argv
    assert "ta-grok-scan-cwd-" in call["cwd"]  # an empty throwaway dir, not the repo
    assert "untrusted" in call["prompt_file"]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("script", "version", "reason"),
    [
        ("scan_grok_ok", "9.9.9", "untested_cli_version"),
        ("grok_names_no_tool", None, "tools_unverified"),
        ("grok_x_tool_leak", None, "tools_unverified"),
        ("grok_x_not_run", None, "x_not_run"),
        ("scan_grok_noname", None, "tools_unverified"),
        ("scan_grok_invalid", None, "invalid_output"),
        ("scan_grok_capacity", None, "provider_capacity"),
        ("grok_rate_limit", None, "rate_limited"),
    ],
)
def test_grok_failures_degrade_but_still_produce_a_scan(ape, grok, script, version, reason):
    grok(script, version)
    result = scan.run_scan(now=NOW)
    assert result["degraded"] is True
    assert result["reason"] == reason
    assert result["degraded_reasons"] == {"grok_x": reason}
    assert result["rows"] and all("grok_x" not in r["sources"] for r in result["rows"])
    assert [r["symbol"] for r in result["rows"]][0] == "GME"
    if version:
        assert grok.calls() == []  # an untested version never reaches the real run


@pytest.mark.unit
def test_grok_not_installed_is_degraded(ape, grok, monkeypatch):
    monkeypatch.setenv("GROK_BIN", "")
    monkeypatch.setenv("PATH", "/nonexistent")
    result = scan.run_scan(now=NOW)
    assert result["degraded_reasons"] == {"grok_x": "not_installed"}


@pytest.mark.unit
def test_no_x_flag_skips_grok_without_degrading(ape, grok):
    result = scan.run_scan(now=NOW, use_x=False)
    assert grok.calls() == [] and result["degraded"] is False
    assert result["sources"]["grok_x"]["status"] == "skipped"


@pytest.mark.unit
def test_apewisdom_down_still_scans_from_grok_and_flags_it(ape, grok):
    ape.down()
    result = scan.run_scan(now=NOW)
    assert result["degraded"] is True and result["degraded_reasons"] == {"apewisdom": "network_error"}
    assert [r["symbol"] for r in result["rows"]] == ["PLTR", "BTC-USD", "TSLA", "BRK-B"]
    assert all(r["sources"] == ["grok_x"] for r in result["rows"])


@pytest.mark.unit
def test_everything_down_gives_an_empty_degraded_scan(ape, grok):
    ape.down()
    grok("scan_grok_capacity")
    result = scan.run_scan(now=NOW)
    assert result["rows"] == [] and result["degraded"] is True
    assert set(result["degraded_reasons"]) == {"apewisdom", "grok_x"}


# --- output files ---------------------------------------------------------------------------

@pytest.mark.unit
def test_write_scan_names_files_by_minute_under_fork_home(ape, grok):
    result = scan.run_scan(now=NOW)
    jp, mp = scan.write_scan(result)
    assert jp == grok.home / "scans" / "2026-10-25T1407.json"
    assert mp == grok.home / "scans" / "2026-10-25T1407.md"
    assert json.loads(jp.read_text())["rows"][0]["symbol"] == "PLTR"
    md = mp.read_text()
    assert md.startswith("# Scan 2026-10-25T14:07:33") and "| PLTR |" in md
    assert "DEGRADED" not in md


@pytest.mark.unit
def test_degraded_markdown_says_so(ape, grok):
    grok("scan_grok_capacity")
    md = scan.render_markdown(scan.run_scan(now=NOW))
    assert "DEGRADED" in md and "provider\\_capacity" in md


@pytest.mark.unit
def test_stored_scan_holds_no_raw_cli_text(ape, grok):
    grok("scan_grok_capacity")
    blob = json.dumps(scan.run_scan(now=NOW))
    assert "HTTP 500" not in blob and "model is at capacity" not in blob


# --- watchlist, analyses --------------------------------------------------------------------

@pytest.mark.unit
def test_watchlist_formats(tmp_path):
    assert scan.read_watchlist(tmp_path) == set()
    (tmp_path / "watchlist.toml").write_text('tickers = ["nvda", "AAPL"]\n')
    assert scan.read_watchlist(tmp_path) == {"NVDA", "AAPL"}
    (tmp_path / "watchlist.toml").write_text('[[ticker]]\nsymbol = "tsla"\n')
    assert scan.read_watchlist(tmp_path) == {"TSLA"}
    (tmp_path / "watchlist.toml").write_text("not = [toml")
    assert scan.read_watchlist(tmp_path) == set()


@pytest.mark.unit
def test_analyze_top_skips_watchlist_and_runs_sequentially(ape, grok):
    result = scan.run_scan(now=NOW)
    calls = []

    def runner(symbol, day, analysts):
        calls.append((symbol, day, analysts))
        return {"symbol": symbol, "status": "ok"}

    out = scan.analyze_top(result, 3, watchlist={"pltr"}, runner=runner)
    assert [c[0] for c in calls] == ["BTC-USD", "GME", "NEWCO"]
    assert [o["symbol"] for o in out] == ["BTC-USD", "GME", "NEWCO"]
    assert calls[0][1] == "2026-10-25"
    assert calls[0][2] == "market,social,news"  # crypto: no fundamentals
    assert calls[1][2] == "market,social,news,fundamentals"


@pytest.mark.unit
def test_analyze_top_reads_the_watchlist_file_and_survives_a_failing_run(ape, grok):
    grok.home.mkdir(parents=True)
    (grok.home / "watchlist.toml").write_text('tickers = ["PLTR", "BTC-USD"]\n')
    result = scan.run_scan(now=NOW)

    def runner(symbol, day, analysts):
        if symbol == "GME":
            raise RuntimeError("boom")
        return {"symbol": symbol, "status": "ok"}

    out = scan.analyze_top(result, 2, runner=runner)
    assert [(o["symbol"], o["status"]) for o in out] == [("GME", "failed"), ("NEWCO", "ok")]


@pytest.mark.unit
def test_analysis_subprocess_passes_every_option_and_closes_stdin(monkeypatch):
    seen = {}

    class FakePopen:
        def __init__(self, argv, **kw):
            seen.update(argv=argv, kw=kw)

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(scan.subprocess, "Popen", FakePopen)
    out = scan.run_analysis_subprocess("GME", "2026-10-25", "market,news")
    argv = seen["argv"]
    assert argv[:3] == [sys.executable, "-m", "cli.main"]
    for flag, val in (("--ticker", "GME"), ("--date", "2026-10-25"), ("--analysts", "market,news")):
        assert argv[argv.index(flag) + 1] == val
    for flag in ("--save", "--no-show", "--html"):
        assert flag in argv
    assert seen["kw"]["stdin"] == subprocess.DEVNULL and out["status"] == "ok"


# --- CLI ------------------------------------------------------------------------------------

@pytest.mark.unit
def test_scan_is_listed_in_help():
    from cli.main import app

    res = CliRunner().invoke(app, ["--help"])
    assert res.exit_code == 0 and "scan" in res.output


@pytest.mark.unit
def test_cli_scan_json_writes_files(ape, grok):
    from cli.main import app

    res = CliRunner().invoke(app, ["scan", "--top", "4", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert len(data["rows"]) == 4 and data["degraded"] is False
    files = sorted((grok.home / "scans").iterdir())
    assert [f.suffix for f in files] == [".json", ".md"]


@pytest.mark.unit
def test_cli_default_top_is_15(ape, grok):
    from cli.main import app

    res = CliRunner().invoke(app, ["scan", "--json"])
    assert res.exit_code == 0
    assert json.loads(res.output)["top"] == 15


@pytest.mark.unit
def test_cli_analyze_top_holds_the_lock_for_the_whole_run(ape, grok, monkeypatch):
    from cli.main import app

    held = []

    def runner(symbol, day, analysts):
        try:
            with lock.run_lock():
                held.append(False)
        except lock.AlreadyRunning:
            held.append(True)
        return {"symbol": symbol, "status": "ok", "returncode": 0}

    monkeypatch.setattr(scan, "run_analysis_subprocess", runner)
    res = CliRunner().invoke(app, ["scan", "--analyze-top", "2", "--json"])
    assert res.exit_code == 0, res.output
    assert held == [True, True]
    data = json.loads(res.output)
    assert [a["symbol"] for a in data["analyses"]] == ["PLTR", "BTC-USD"]
    saved = json.loads(next((grok.home / "scans").glob("*.json")).read_text())
    assert len(saved["analyses"]) == 2
    with lock.run_lock():  # released afterwards
        pass


@pytest.mark.unit
def test_cli_second_instance_exits_3(ape, grok):
    from cli.main import app

    with lock.run_lock():
        res = CliRunner().invoke(app, ["scan", "--json"])
    assert res.exit_code == 3
    assert "already running" in res.output.lower()
    assert grok.calls() == []
