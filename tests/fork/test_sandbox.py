import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.fork.sandbox import FAKES_BIN, FIXTURES_DIR, RealCLIBlocked, check_command

REAL = Path.home() / ".local" / "bin"


@pytest.mark.parametrize("name", ["claude", "grok", "codex"])
def test_which_resolves_to_fake(name):
    assert Path(shutil.which(name)).parent == FAKES_BIN
    assert os.access(FAKES_BIN / name, os.X_OK)


@pytest.mark.parametrize("name", ["claude", "grok", "codex"])
def test_real_binary_path_is_blocked(name):
    with pytest.raises(RealCLIBlocked):
        subprocess.run([str(REAL / name), "--version"])
    with pytest.raises(RealCLIBlocked):
        subprocess.Popen([name], executable=str(REAL / name))
    with pytest.raises(RealCLIBlocked):
        subprocess.check_output(f"{REAL / name} -p hi", shell=True)
    with pytest.raises(RealCLIBlocked):
        os.system(f"{REAL / name} -p hi")


def test_fake_and_unrelated_commands_allowed():
    check_command(["claude", "-p"])
    check_command([str(FAKES_BIN / "grok")])
    check_command(["echo", "claude"])
    out = subprocess.run(["claude", "--version"], capture_output=True, text=True)
    assert "fake" in out.stdout


@pytest.mark.integration
def test_integration_tests_are_exempt():
    # collected but deselected by default; when selected, nothing is patched
    assert subprocess.Popen.__init__.__qualname__ == "Popen.__init__"


def _run(cli, args, tmp_path, monkeypatch, script=None, stdin=""):
    log = tmp_path / "log.jsonl"
    monkeypatch.setenv("FAKE_CLI_LOG", str(log))
    if script:
        monkeypatch.setenv("FAKE_CLI_SCRIPT", script)
    res = subprocess.run([cli, *args], input=stdin, capture_output=True, text=True)
    entries = [json.loads(line) for line in log.read_text().splitlines()]
    return res, entries


def test_claude_default_shape_and_log(tmp_path, monkeypatch):
    res, entries = _run("claude", ["-p", "--output-format", "json"], tmp_path, monkeypatch, stdin="hello")
    data = json.loads(res.stdout)
    assert data["result"] == "canned claude reply"
    assert data["structured_output"] is None and data["is_error"] is False
    assert {"session_id", "total_cost_usd", "duration_ms", "usage"} <= set(data)
    assert set(data["usage"]) == {
        "input_tokens",
        "output_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
    }
    assert entries == [{"cli": "claude", "argv": ["-p", "--output-format", "json"], "stdin": "hello"}]


def test_claude_json_schema_returns_structured_output(tmp_path, monkeypatch):
    res, _ = _run("claude", ["-p", "--json-schema", "{}"], tmp_path, monkeypatch)
    assert json.loads(res.stdout)["structured_output"] == {
        "rating": "Hold",
        "summary": "canned structured claude output",
    }


def test_grok_default_shape(tmp_path, monkeypatch):
    res, entries = _run("grok", ["-p", "--output-format", "json"], tmp_path, monkeypatch, stdin="q")
    data = json.loads(res.stdout)
    assert data["text"] == "canned grok reply" and data["stopReason"] == "end_turn"
    assert {"sessionId", "requestId", "total_cost_usd", "modelUsage"} <= set(data)
    assert set(data["usage"]) == {"input_tokens", "output_tokens", "reasoning_tokens", "total_tokens"}
    assert entries[0]["stdin"] == "q" and entries[0]["cli"] == "grok"


def test_grok_json_schema_puts_json_in_text(tmp_path, monkeypatch):
    res, _ = _run("grok", ["-p", "--json-schema", "{}"], tmp_path, monkeypatch)
    data = json.loads(res.stdout)
    assert json.loads(data["text"]) == {"rating": "Buy", "summary": "canned structured grok output"}
    assert data["structured_output"] is None


@pytest.mark.parametrize(
    "cli,script,needle",
    [
        ("claude", "claude_rate_limit", "limit"),
        ("claude", "claude_not_logged_in", "Not logged in"),
        ("grok", "grok_rate_limit", "rate limit"),
        ("grok", "grok_not_logged_in", "not logged in"),
        ("codex", "codex_not_logged_in", "Not logged in"),
    ],
)
def test_error_modes(cli, script, needle, tmp_path, monkeypatch):
    res, _ = _run(cli, ["-p"], tmp_path, monkeypatch, script=script)
    assert res.returncode != 0
    assert needle in res.stdout + res.stderr


def test_script_by_path_and_missing(tmp_path, monkeypatch):
    res, _ = _run("claude", ["-p"], tmp_path, monkeypatch, script=str(FIXTURES_DIR / "claude_default.json"))
    assert res.returncode == 0
    res, _ = _run("claude", ["-p"], tmp_path, monkeypatch, script="nope")
    assert res.returncode == 97


def test_codex_default(tmp_path, monkeypatch):
    res, _ = _run("codex", ["exec"], tmp_path, monkeypatch)
    assert json.loads(res.stdout)["text"] == "canned codex reply"
