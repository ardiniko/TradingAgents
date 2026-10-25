"""T3.4: systemd user timer templates and installer (never touches real systemd)."""

from __future__ import annotations

import configparser
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
UNITS = ROOT / "scripts" / "systemd"
SCRIPT = ROOT / "scripts" / "install-timer.sh"
SCHEDULE = "Mon..Fri *-*-* 08:00:00 America/New_York"


def _parse(path: Path) -> configparser.ConfigParser:
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    cp.optionxform = str  # type: ignore[assignment]
    cp.read_string(path.read_text())
    return cp


def _shim(bin_dir: Path, name: str, body: str) -> None:
    p = bin_dir / name
    p.write_text("#!/usr/bin/env bash\n" + body + "\n")
    p.chmod(p.stat().st_mode | stat.S_IXUSR)


@pytest.fixture
def env(tmp_path: Path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    _shim(bin_dir, "systemctl", f'echo "systemctl $*" >> "{log}"')
    _shim(bin_dir, "loginctl", 'echo "Linger=no"')
    _shim(bin_dir, "uv", "exit 0")
    home = tmp_path / "home"
    home.mkdir()
    e = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(home),
        "USER": "tester",
        "TA_SYSTEMD_USER_DIR": str(tmp_path / "units"),
    }
    return e, log, tmp_path


def _run(env_, *args):
    return subprocess.run(
        ["bash", str(SCRIPT), *args], env=env_, capture_output=True, text=True, timeout=30
    )


def test_timer_template():
    t = _parse(UNITS / "tradingagents-daily.timer")
    assert t["Timer"]["OnCalendar"] == SCHEDULE
    assert t["Timer"]["Persistent"] == "true"
    assert t["Timer"]["RandomizedDelaySec"] == "0"
    assert t["Timer"]["Unit"] == "tradingagents-daily.service"
    assert t["Install"]["WantedBy"] == "timers.target"


def test_service_template():
    path = UNITS / "tradingagents-daily.service"
    text = path.read_text()
    s = _parse(path)["Service"]
    assert s["Type"] == "oneshot"
    assert s["WorkingDirectory"] == "@REPO@"
    assert s["ExecStart"] == "@UV@ run --no-sync --project @REPO@ tradingagents daily --trigger timer"
    assert s["TimeoutStartSec"] == "4h"
    assert s["Nice"] == "5"
    assert s["StandardOutput"] == "journal"
    assert "EnvironmentFile" not in text
    for key in ("API_KEY", "AUTH_TOKEN", "BASE_URL", "SECRET"):
        assert key not in text
    envs = [ln for ln in text.splitlines() if ln.startswith("Environment=")]
    assert "Environment=TRADINGAGENTS_NO_UPDATE_CHECK=1" in envs
    assert any(
        ln.startswith("Environment=PATH=") and "@HOME@/.local/bin" in ln for ln in envs
    )


def test_installer_script_syntax():
    assert subprocess.run(["bash", "-n", str(SCRIPT)]).returncode == 0
    if shutil.which("shellcheck"):
        assert subprocess.run(["shellcheck", str(SCRIPT)]).returncode == 0


def test_dry_run_renders_without_touching_systemd(env):
    e, log, tmp = env
    r = _run(e, "--dry-run")
    assert r.returncode == 0, r.stderr
    assert f"WorkingDirectory={ROOT}" in r.stdout
    assert f"ExecStart={tmp / 'bin' / 'uv'} run --no-sync --project {ROOT} tradingagents daily --trigger timer" in r.stdout
    assert f"{tmp / 'home'}/.local/bin" in r.stdout
    assert "@REPO@" not in r.stdout and "@UV@" not in r.stdout and "@HOME@" not in r.stdout
    assert SCHEDULE in r.stdout
    assert "linger is OFF" in r.stdout
    assert not log.exists()
    assert not (tmp / "units").exists()


def test_install_idempotent_and_uninstall(env):
    e, log, tmp = env
    units = tmp / "units"
    for _ in range(2):
        r = _run(e, "--allow-no-env")
        assert r.returncode == 0, r.stderr
    svc = (units / "tradingagents-daily.service").read_text()
    assert f"WorkingDirectory={ROOT}" in svc
    assert (units / "tradingagents-daily.timer").read_text().count("OnCalendar=") == 1
    calls = log.read_text()
    assert "systemctl --user daemon-reload" in calls
    assert "systemctl --user enable --now tradingagents-daily.timer" in calls
    assert "systemctl --user list-timers tradingagents-daily.timer" in calls
    assert "linger is OFF" in r.stdout

    r = _run(e, "--uninstall")
    assert r.returncode == 0, r.stderr
    assert not (units / "tradingagents-daily.service").exists()
    assert not (units / "tradingagents-daily.timer").exists()
    assert "systemctl --user disable --now tradingagents-daily.timer" in log.read_text()
    assert _run(e, "--uninstall").returncode == 0  # idempotent


@pytest.fixture
def fake_repo(env):
    """A copy of scripts/ under a temp repo root, so the pre-flight sees controlled .env/.venv."""
    e, log, tmp = env
    repo = tmp / "repo"
    shutil.copytree(ROOT / "scripts", repo / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    script = repo / "scripts" / "install-timer.sh"
    return e, log, tmp, repo, script


def _run_script(script: Path, env_, *args):
    return subprocess.run(["bash", str(script), *args], env=env_, capture_output=True, text=True, timeout=30)


def test_preflight_refuses_without_env_file(fake_repo):
    e, log, tmp, repo, script = fake_repo
    (repo / ".venv").mkdir()
    r = _run_script(script, e)
    assert r.returncode == 2
    assert ".env is missing" in r.stderr
    assert not log.exists() and not (tmp / "units").exists()


def test_preflight_refuses_without_venv(fake_repo):
    e, log, tmp, repo, script = fake_repo
    (repo / ".env").write_text("X=1\n")
    r = _run_script(script, e)
    assert r.returncode == 2
    assert "uv sync --frozen" in r.stderr
    assert not log.exists() and not (tmp / "units").exists()


def test_preflight_passes_with_env_and_venv(fake_repo):
    e, log, tmp, repo, script = fake_repo
    (repo / ".env").write_text("X=1\n")
    (repo / ".venv").mkdir()
    r = _run_script(script, e)
    assert r.returncode == 0, r.stderr
    svc = (tmp / "units" / "tradingagents-daily.service").read_text()
    assert f"WorkingDirectory={repo}" in svc and "run --no-sync --project" in svc


def test_allow_no_env_bypasses_preflight(fake_repo):
    e, _, tmp, _, script = fake_repo
    assert _run_script(script, e, "--allow-no-env").returncode == 0


def test_print_next_and_bad_arg(env):
    e, log, _ = env
    r = _run(e, "--print-next")
    assert r.returncode == 0
    assert "list-timers tradingagents-daily.timer" in log.read_text()
    assert _run(e, "--bogus").returncode == 2


def test_linger_yes_message(env):
    e, _, tmp = env
    _shim(tmp / "bin", "loginctl", 'echo "Linger=yes"')
    r = _run(e, "--dry-run")
    assert "linger: yes" in r.stdout and "linger is OFF" not in r.stdout


@pytest.mark.skipif(not shutil.which("systemd-analyze"), reason="systemd-analyze unavailable")
def test_systemd_analyze_calendar():
    r = subprocess.run(
        ["systemd-analyze", "calendar", SCHEDULE], capture_output=True, text=True
    )
    assert r.returncode == 0, r.stderr


@pytest.mark.skipif(not shutil.which("systemd-analyze"), reason="systemd-analyze unavailable")
def test_systemd_analyze_verify_rendered(env):
    e, _, tmp = env
    out = tmp / "render"
    out.mkdir()
    dry = _run(e, "--dry-run").stdout
    cur = None
    parts: dict[str, list[str]] = {}
    for line in dry.splitlines():
        if line.startswith("# --- "):
            cur = Path(line[6:]).name
            parts[cur] = []
        elif cur and not line.startswith(("linger", "NOTE", "      ")):
            parts[cur].append(line)
    for name, lines in parts.items():
        (out / name).write_text("\n".join(lines) + "\n")
    # real uv path is needed for verify to accept ExecStart
    real_uv = shutil.which("uv", path="/usr/bin:/usr/local/bin:" + os.environ["PATH"])
    if real_uv:
        svc = out / "tradingagents-daily.service"
        svc.write_text(svc.read_text().replace(str(tmp / "bin" / "uv"), real_uv))
    r = subprocess.run(
        [
            "systemd-analyze",
            "--user",
            "verify",
            str(out / "tradingagents-daily.service"),
            str(out / "tradingagents-daily.timer"),
        ],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stdout + r.stderr
