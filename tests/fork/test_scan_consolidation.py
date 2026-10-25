"""T2.8: one "which tools ran", shared paths, public ApeWisdom names, unknown asset class. Offline."""

import json
import logging
from datetime import datetime
from pathlib import Path

import pytest

from tradingagents.fork import asset_class, lock, paths, scan
from tradingagents.fork.doctor import TESTED_GROK_VERSION
from tradingagents.fork.sentiment import apewisdom, x_grok

FIX = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 10, 25, 14, 7, 33)


def _stream(name):
    return "\n".join(json.dumps(e) for e in json.loads((FIX / name).read_text())["_stream"])


# --- one implementation of "which tools ran" ---------------------------------------------------

@pytest.mark.unit
def test_live_shape_stream_counts_rawoutput_name_not_the_display_label():
    x, other = x_grok.completed_tool_names(_stream("scan_grok_ok.json"))
    assert x and all(n.startswith("x_") for n in x)
    assert other == []


@pytest.mark.unit
def test_completed_call_with_only_the_display_label_fails_closed():
    x, other = x_grok.completed_tool_names(_stream("scan_grok_noname.json"))
    assert x == []
    assert other  # never read as an X run


@pytest.mark.unit
def test_completed_call_with_no_name_at_all_is_unknown():
    raw = json.dumps({"type": "tool_call_update", "toolCallId": "z", "status": "completed", "rawOutput": {}})
    assert x_grok.completed_tool_names(raw) == ([], ["unknown"])


@pytest.mark.unit
def test_in_progress_calls_and_answer_text_never_count():
    raw = "\n".join(json.dumps(e) for e in [
        {"type": "tool_call_update", "toolCallId": "a", "status": "in_progress", "rawOutput": {"name": "x_keyword_search"}},
        {"type": "text", "data": "x_keyword_search"},
    ])
    # T2.10: a call that never completes is foreign (fail closed), even if it names an X tool
    assert x_grok.completed_tool_names(raw) == ([], ["unknown"])


@pytest.mark.unit
def test_parse_stream_agrees_with_completed_tool_names():
    raw = _stream("scan_grok_ok.json")
    parsed = x_grok.parse_stream(raw)
    assert (parsed.x_tools, parsed.foreign_tools) == x_grok.completed_tool_names(raw)


@pytest.mark.unit
def test_scan_has_no_private_tool_parser():
    assert not hasattr(scan, "completed_tools")
    assert not hasattr(scan, "_run_grok")


# --- shared helpers and public names -----------------------------------------------------------

@pytest.mark.unit
def test_fork_home_is_one_helper(monkeypatch, tmp_path):
    monkeypatch.setenv("TRADINGAGENTS_FORK_HOME", str(tmp_path / "h"))
    assert paths.fork_home() == tmp_path / "h"
    assert lock.fork_home is paths.fork_home and x_grok.fork_home is paths.fork_home
    monkeypatch.setenv("TRADINGAGENTS_FORK_HOME", "")
    assert paths.fork_home() == Path.home() / ".tradingagents" / "fork"


@pytest.mark.unit
def test_apewisdom_public_names_and_old_aliases():
    assert apewisdom._page is apewisdom.fetch_page
    assert apewisdom._Failure is apewisdom.ApeFailure
    assert issubclass(apewisdom.ApeFailure, Exception)
    assert apewisdom.ApeFailure("timeout").reason == "timeout"


# --- X buzz accounting -------------------------------------------------------------------------

@pytest.fixture
def grok(monkeypatch, tmp_path):
    monkeypatch.setenv("TRADINGAGENTS_FORK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("FAKE_CLI_LOG", str(tmp_path / "calls.jsonl"))
    monkeypatch.setenv("FAKE_CLI_VERSION", TESTED_GROK_VERSION)

    def use(script):
        monkeypatch.setenv("FAKE_CLI_SCRIPT", str(FIX / f"{script}.json") if script.startswith("scan_") else script)

    use("scan_grok_ok")
    return use


@pytest.mark.unit
def test_buzz_call_records_usage_and_wall_ms(grok):
    status, items = scan.fetch_x_buzz("2026-10-25")
    assert status.status == "ok" and items
    assert status.usage["total_tokens"] > 0
    assert isinstance(status.usage["wall_ms"], int) and status.usage["wall_ms"] >= 0


@pytest.mark.unit
def test_failed_buzz_call_still_records_usage_and_wall_ms(grok):
    grok("scan_grok_capacity")
    status, _ = scan.fetch_x_buzz("2026-10-25")
    assert status.status == "unavailable" and status.reason == "provider_capacity"
    assert "wall_ms" in status.usage


# --- unknown asset class -----------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _fresh_class_cache():
    asset_class.clear_cache()
    yield
    asset_class.clear_cache()


@pytest.mark.unit
@pytest.mark.parametrize("symbol", ["ZEC", "HYPE", "zec"])
def test_unresolvable_x_only_ticker_is_unknown(monkeypatch, symbol):
    monkeypatch.setattr(asset_class, "_lookup_info", lambda s: None)
    assert asset_class.classify(symbol) == "unknown"


@pytest.mark.unit
def test_lookup_exception_is_unknown_not_a_crash(monkeypatch):
    def boom(symbol):
        raise RuntimeError("offline")

    monkeypatch.setattr(asset_class, "_lookup_info", boom)
    assert asset_class.classify("ZEC") == "unknown"


@pytest.mark.unit
def test_known_crypto_base_and_suffixes_are_not_unknown(monkeypatch):
    monkeypatch.setattr(asset_class, "_lookup_info", lambda s: None)
    assert asset_class.classify("BTC") == "crypto"
    assert asset_class.classify("BTC-USD") == "crypto"
    assert asset_class.classify("VOD.L") == "non_us_equity"


@pytest.mark.unit
def test_resolved_symbol_keeps_its_class(monkeypatch):
    monkeypatch.setattr(asset_class, "_lookup_info", lambda s: {"quoteType": "EQUITY", "exchange": "NMS"})
    assert asset_class.classify("PLTR") == "us_equity"


@pytest.mark.unit
def test_explicit_run_treats_unknown_like_us_equity(monkeypatch):
    monkeypatch.setattr(asset_class, "_lookup_info", lambda s: None)
    four = ("market", "social", "news", "fundamentals")
    assert asset_class.analysts_for("ZEC", four, {"fork": {}}, environ={"TRADINGAGENTS_FORK": "1"}) == four


def _scan(rows):
    return {"date": "2026-10-25", "rows": rows}


def _row(symbol, sources):
    return {"symbol": symbol, "sources": sources}


@pytest.mark.unit
def test_analyze_top_skips_unknown_with_a_note_and_record(caplog):
    ran = []

    def runner(symbol, day, analysts):
        ran.append(symbol)
        return {"symbol": symbol, "status": "ok"}

    rows = [_row("ZEC", ["grok_x"]), _row("PLTR", ["apewisdom", "grok_x"]), _row("NEWX", ["grok_x"])]
    classes = {"ZEC": "unknown", "NEWX": "us_equity"}
    with caplog.at_level(logging.INFO, logger="tradingagents.fork.scan"):
        out = scan.analyze_top(
            _scan(rows), 2, watchlist=set(), runner=runner, classifier=lambda s: classes[s]
        )
    assert ran == ["PLTR", "NEWX"]  # the skip does not use up a slot
    assert out[0] == {"symbol": "ZEC", "status": "skipped", "skipped": "unknown_asset_class"}
    assert [o["status"] for o in out[1:]] == ["ok", "ok"]
    assert "ZEC" in caplog.text and "unknown" in caplog.text


@pytest.mark.unit
def test_analyze_top_default_classifier_failure_skips_x_only_rows(monkeypatch):
    monkeypatch.setattr(asset_class, "_lookup_info", lambda s: None)
    ran = []
    out = scan.analyze_top(
        _scan([_row("HYPE", ["grok_x"]), _row("BTC-USD", ["grok_x"])]), 5, watchlist=set(),
        runner=lambda s, d, a: ran.append(s) or {"symbol": s, "status": "ok"},
    )
    assert ran == ["BTC-USD"]
    assert out[0]["skipped"] == "unknown_asset_class"
