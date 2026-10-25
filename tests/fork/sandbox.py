"""PATH sandbox: tests only ever see the fake subscription CLIs.

An autouse fixture (imported by tests/conftest.py) puts ``fakes/bin`` first on
PATH, so ``shutil.which("claude"|"grok"|"codex")`` resolves to a fake, and makes
any attempt to execute a real binary of those names raise ``RealCLIBlocked``.
Tests marked ``integration`` are exempt.

Env vars read by the fakes: ``FAKE_CLI_SCRIPT`` (fixture path or name, see
``fakes/fixtures``) and ``FAKE_CLI_LOG`` (file that gets one JSON line per call).
"""

import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

FAKES_DIR = Path(__file__).parent / "fakes"
FAKES_BIN = FAKES_DIR / "bin"
FIXTURES_DIR = FAKES_DIR / "fixtures"
CLI_NAMES = frozenset({"claude", "grok", "codex"})


class RealCLIBlocked(RuntimeError):
    """A test tried to execute a real claude/grok/codex binary."""


def check_command(args, executable=None, shell=False):
    """Raise RealCLIBlocked unless ``args`` would run a fake (or an unrelated program)."""
    if executable is not None:
        target = os.fsdecode(executable)
    elif isinstance(args, (str, bytes, os.PathLike)):
        text = os.fsdecode(args)
        target = (shlex.split(text) or [""])[0] if shell else text
    else:
        args = list(args)
        target = os.fsdecode(args[0]) if args else ""
    if not target or Path(target).name not in CLI_NAMES:
        return
    resolved = shutil.which(target)
    if resolved is not None and Path(resolved).resolve().parent == FAKES_BIN.resolve():
        return
    raise RealCLIBlocked(f"test tried to run a real CLI: {target!r}")


def install(monkeypatch):
    """Activate the sandbox on ``monkeypatch`` (undone at teardown)."""
    monkeypatch.setenv("PATH", f"{FAKES_BIN}{os.pathsep}{os.environ.get('PATH', '')}")
    real_init = subprocess.Popen.__init__

    def guarded_init(self, args, *a, **kw):
        check_command(args, kw.get("executable"), kw.get("shell", False))
        return real_init(self, args, *a, **kw)

    monkeypatch.setattr(subprocess.Popen, "__init__", guarded_init)
    real_system = os.system

    def guarded_system(command):
        check_command(command, shell=True)
        return real_system(command)

    monkeypatch.setattr(os, "system", guarded_system)


@pytest.fixture(autouse=True)
def _cli_sandbox(request, monkeypatch):
    if request.node.get_closest_marker("integration"):
        return
    install(monkeypatch)
