import json
import os
import shutil
import subprocess
import sys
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
    assert set(data["usage"]) == {
        "input_tokens",
        "output_tokens",
        "reasoning_tokens",
        "total_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
    }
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


# ---- T0.6: bypasses -------------------------------------------------------


@pytest.fixture
def evil_bin(tmp_path):
    """A dir with executable claude/grok/codex that would leave a marker if ever run."""
    d = tmp_path / "evilbin"
    d.mkdir()
    marker = tmp_path / "EXECUTED"
    for name in ("claude", "grok", "codex"):
        f = d / name
        f.write_text(f"#!/bin/sh\ntouch {marker}\n")
        f.chmod(0o755)
    return d


@pytest.fixture
def marker(tmp_path):
    return tmp_path / "EXECUTED"


def _evil_env(evil_bin):
    return {"PATH": f"{evil_bin}{os.pathsep}/usr/bin:/bin"}


def test_sh_dash_c_blocked(evil_bin, marker):
    with pytest.raises(RealCLIBlocked):
        subprocess.run(["sh", "-c", f"{evil_bin}/claude -p x"])
    assert not marker.exists()


def test_bash_lc_blocked(evil_bin, marker):
    with pytest.raises(RealCLIBlocked):
        subprocess.run(["bash", "-lc", f"echo hi; {evil_bin}/grok -p x"])
    assert not marker.exists()


def test_env_claude_blocked_with_custom_path(evil_bin, marker):
    with pytest.raises(RealCLIBlocked):
        subprocess.run(["env", "claude"], env=_evil_env(evil_bin))
    assert not marker.exists()


def test_env_with_assignment_blocked(evil_bin, marker):
    with pytest.raises(RealCLIBlocked):
        subprocess.run(["env", "FOO=1", "claude"], env=_evil_env(evil_bin))
    assert not marker.exists()


def test_cd_and_home_path_blocked():
    with pytest.raises(RealCLIBlocked):
        subprocess.run("cd x && ~/.local/bin/claude", shell=True)
    with pytest.raises(RealCLIBlocked):
        subprocess.run(["sh", "-c", "cd x;~/.local/bin/codex"])


def test_usr_bin_env_grok_blocked(evil_bin, marker):
    with pytest.raises(RealCLIBlocked):
        subprocess.run(["/usr/bin/env", "grok"], env=_evil_env(evil_bin))
    assert not marker.exists()


def test_shell_string_blocked_with_custom_path(evil_bin, marker):
    with pytest.raises(RealCLIBlocked):
        subprocess.Popen("claude -p", shell=True, env=_evil_env(evil_bin))
    assert not marker.exists()


def test_custom_env_path_first_real_blocked(evil_bin, marker):
    with pytest.raises(RealCLIBlocked):
        subprocess.run(["claude", "--version"], env=_evil_env(evil_bin))
    assert not marker.exists()


def test_custom_env_path_with_fakes_allowed():
    env = {**os.environ, "PATH": f"{FAKES_BIN}{os.pathsep}/usr/bin:/bin"}
    out = subprocess.run(["claude", "--version"], env=env, capture_output=True, text=True)
    assert "fake" in out.stdout


def test_unterminated_quote_falls_back():
    with pytest.raises(RealCLIBlocked):
        check_command(f'echo "unterminated; {REAL}/claude')


def test_legitimate_subprocess_still_works():
    for cmd in (["git", "--version"], [sys.executable, "-c", "print(1)"], ["sh", "-c", "echo ok; true"]):
        assert subprocess.run(cmd, capture_output=True).returncode == 0
    if shutil.which("uv"):
        assert subprocess.run(["uv", "--version"], capture_output=True).returncode == 0


def test_directory_named_like_cli_not_blocked(tmp_path):
    d = tmp_path / "claude"
    d.mkdir()
    check_command(["ls", str(d)])


# ---- exec / spawn / pty families -----------------------------------------

_BLOCKED = "/nonexistent-real-bin/claude"


def _exec_cases():
    cases = [
        ("execv", lambda t: (t, [t])),
        ("execve", lambda t: (t, [t], {})),
        ("execvp", lambda t: (t, [t])),
        ("execvpe", lambda t: (t, [t], {})),
        ("execl", lambda t: (t, t)),
        ("execle", lambda t: (t, t, {})),
        ("execlp", lambda t: (t, t)),
        ("execlpe", lambda t: (t, t, {})),
        ("spawnv", lambda t: (os.P_WAIT, t, [t])),
        ("spawnve", lambda t: (os.P_WAIT, t, [t], {})),
        ("spawnvp", lambda t: (os.P_WAIT, t, [t])),
        ("spawnvpe", lambda t: (os.P_WAIT, t, [t], {})),
        ("spawnl", lambda t: (os.P_WAIT, t, t)),
        ("spawnle", lambda t: (os.P_WAIT, t, t, {})),
        ("spawnlp", lambda t: (os.P_WAIT, t, t)),
        ("spawnlpe", lambda t: (os.P_WAIT, t, t, {})),
        ("posix_spawn", lambda t: (t, [t], {})),
        ("posix_spawnp", lambda t: (t, [t], {})),
    ]
    return [c for c in cases if hasattr(os, c[0])]


@pytest.mark.parametrize("name,build", _exec_cases(), ids=[c[0] for c in _exec_cases()])
def test_exec_family_blocked(name, build, evil_bin, marker):
    with pytest.raises(RealCLIBlocked):
        getattr(os, name)(*build(str(evil_bin / "claude")))
    assert not marker.exists()
    with pytest.raises(RealCLIBlocked):
        getattr(os, name)(*build(_BLOCKED))


def test_exec_family_inspects_argv_elements(evil_bin, marker):
    with pytest.raises(RealCLIBlocked):
        os.execv("/bin/sh", ["sh", "-c", f"{evil_bin}/claude -p"])
    with pytest.raises(RealCLIBlocked):
        os.posix_spawn("/bin/sh", ["sh", "-c", f"{evil_bin}/grok"], {})
    assert not marker.exists()


def test_exec_guard_uses_env_path(evil_bin, marker):
    with pytest.raises(RealCLIBlocked):
        os.posix_spawnp("env", ["env", "claude"], _evil_env(evil_bin))
    assert not marker.exists()


def test_pty_spawn_blocked(evil_bin, marker):
    import pty

    with pytest.raises(RealCLIBlocked):
        pty.spawn([str(evil_bin / "claude"), "-p"])
    with pytest.raises(RealCLIBlocked):
        pty.spawn(["sh", "-c", f"{evil_bin}/codex"])
    assert not marker.exists()


def test_spawn_allows_fake():
    assert os.spawnv(os.P_WAIT, str(FAKES_BIN / "claude"), ["claude", "--version"]) == 0


# ---- config dirs / fixtures ----------------------------------------------


def test_config_dirs_point_at_tmp():
    # GROK_HOME: ~/.grok/docs/user-guide/05-configuration.md ("Override config directory")
    claude_dir, grok_dir = Path(os.environ["CLAUDE_CONFIG_DIR"]), Path(os.environ["GROK_HOME"])
    assert claude_dir.is_dir() and grok_dir.is_dir()
    assert claude_dir != grok_dir
    for d in (claude_dir, grok_dir):
        assert d != Path.home() / ".claude" and d != Path.home() / ".grok"
        assert not any(d.iterdir())


@pytest.mark.parametrize("cli", ["grok", "codex"])
def test_unmeasured_error_fixtures_flagged_and_stripped(cli, tmp_path, monkeypatch):
    names = [p.stem for p in FIXTURES_DIR.glob(f"{cli}_*.json") if "default" not in p.stem]
    assert names
    for name in names:
        assert json.loads((FIXTURES_DIR / f"{name}.json").read_text()).get("_unmeasured") is True
        res, _ = _run(cli, ["-p"], tmp_path, monkeypatch, script=name)
        assert "_unmeasured" not in res.stdout + res.stderr


def test_unmeasured_stripped_from_stdout(tmp_path, monkeypatch):
    f = tmp_path / "f.json"
    f.write_text(json.dumps({"text": "x", "_unmeasured": True}))
    res, _ = _run("grok", ["-p"], tmp_path, monkeypatch, script=str(f))
    assert json.loads(res.stdout) == {"text": "x"}
