"""Run profiles and the analysis child's environment (T3.5)."""

import pytest

from tradingagents.default_config import DEFAULT_CONFIG
from tradingagents.fork import profiles, watchlist

pytestmark = pytest.mark.unit


def test_lean_profile_values():
    assert profiles.profile_env("lean") == {
        "TRADINGAGENTS_MAX_DEBATE_ROUNDS": "1",
        "TRADINGAGENTS_MAX_RISK_ROUNDS": "1",
        "TRADINGAGENTS_MAX_TOOL_ROUNDS": "8",
    }
    assert profiles.DEFAULT_PROFILE == "lean"


def test_full_profile_is_upstream_defaults():
    env = profiles.profile_env("full")
    assert env["TRADINGAGENTS_MAX_DEBATE_ROUNDS"] == str(DEFAULT_CONFIG["max_debate_rounds"])
    assert env["TRADINGAGENTS_MAX_RISK_ROUNDS"] == str(DEFAULT_CONFIG["max_risk_discuss_rounds"])
    assert env["TRADINGAGENTS_MAX_TOOL_ROUNDS"] == str(DEFAULT_CONFIG["max_tool_rounds"])


def test_profile_env_returns_a_copy_and_rejects_unknown():
    profiles.profile_env("lean")["TRADINGAGENTS_MAX_TOOL_ROUNDS"] = "99"
    assert profiles.profile_env("lean")["TRADINGAGENTS_MAX_TOOL_ROUNDS"] == "8"
    with pytest.raises(ValueError):
        profiles.profile_env("turbo")


def test_child_env_overrides_scrubs_and_defaults():
    base = {"PATH": "/bin", "XAI_API_KEY": "", "XAI_BASE_URL": "x", "ANTHROPIC_API_KEY": "k",
            "ANTHROPIC_AUTH_TOKEN": "t", "ANTHROPIC_BASE_URL": "u", "TRADINGAGENTS_MAX_TOOL_ROUNDS": "99"}
    env = profiles.child_env(base, profile="lean", run_id=7, trigger="timer")
    assert env["PATH"] == "/bin"
    for name in ("XAI_API_KEY", "XAI_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
        assert name not in env
    assert env["TRADINGAGENTS_MAX_TOOL_ROUNDS"] == "8"
    assert env["TRADINGAGENTS_RUN_ID"] == "7" and env["TRADINGAGENTS_RUN_TRIGGER"] == "timer"
    assert env["TRADINGAGENTS_NO_UPDATE_CHECK"] == "1"
    assert env["TRADINGAGENTS_OUTPUT_LANGUAGE"] == "English"


def test_child_env_keeps_an_owner_language_and_treats_empty_as_unset():
    assert profiles.child_env({"TRADINGAGENTS_OUTPUT_LANGUAGE": "Turkish"})["TRADINGAGENTS_OUTPUT_LANGUAGE"] == "Turkish"
    assert profiles.child_env({"TRADINGAGENTS_OUTPUT_LANGUAGE": " "})["TRADINGAGENTS_OUTPUT_LANGUAGE"] == "English"


def test_env_keys_lists_names_only():
    keys = profiles.env_keys("lean")
    assert "TRADINGAGENTS_RUN_ID" in keys and "TRADINGAGENTS_MAX_TOOL_ROUNDS" in keys
    assert all(k.startswith("TRADINGAGENTS_") for k in keys)


# --- watchlist (same slice) -----------------------------------------------------------------

def test_watchlist_symbols_order_dedupe_validate(tmp_path):
    (tmp_path / "watchlist.toml").write_text(
        'symbols = ["spy", "NVDA", "SPY", "BTC-USD", "bad symbol", "../x", "", "BRK.B", "^GSPC"]\n')
    wl = watchlist.load(tmp_path)
    assert wl.symbols == ["SPY", "NVDA", "BTC-USD", "BRK.B", "^GSPC"]
    assert len(wl.invalid) == 3 and wl.exists
    assert any("invalid" in w for w in wl.warnings)


def test_watchlist_accepts_the_older_formats(tmp_path):
    for text in ('tickers = ["nvda", "AAPL"]\n', '[[ticker]]\nsymbol = "nvda"\n[[ticker]]\nsymbol = "AAPL"\n',
                 'watchlist = ["NVDA", "AAPL"]\n'):
        (tmp_path / "watchlist.toml").write_text(text)
        assert watchlist.read_symbols(tmp_path) == ["NVDA", "AAPL"]


def test_watchlist_missing_or_broken_is_empty(tmp_path):
    wl = watchlist.load(tmp_path)
    assert wl.symbols == [] and not wl.exists
    (tmp_path / "watchlist.toml").write_text("not = [toml")
    assert watchlist.read_symbols(tmp_path) == []


def test_watchlist_warns_above_ten(tmp_path):
    names = [f"AB{chr(65 + i)}" for i in range(11)]
    (tmp_path / "watchlist.toml").write_text("symbols = " + str(names).replace("'", '"') + "\n")
    wl = watchlist.load(tmp_path)
    assert len(wl.symbols) == 11 and any("more than 10" in w for w in wl.warnings)
    (tmp_path / "watchlist.toml").write_text("symbols = " + str(names[:10]).replace("'", '"') + "\n")
    assert watchlist.load(tmp_path).warnings == []


def test_scan_keeps_its_old_reader_name(tmp_path):
    from tradingagents.fork import scan

    (tmp_path / "watchlist.toml").write_text('symbols = ["nvda", "AAPL"]\n')
    assert scan.read_watchlist(tmp_path) == {"NVDA", "AAPL"}
