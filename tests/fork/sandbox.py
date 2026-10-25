"""PATH sandbox: tests only ever see the fake subscription CLIs.

An autouse fixture (imported by tests/conftest.py) puts ``fakes/bin`` first on
PATH, so ``shutil.which("claude"|"grok"|"codex")`` resolves to a fake, and makes
any attempt to execute a real binary of those names raise ``RealCLIBlocked``.
The guard covers ``subprocess.Popen``, ``os.system``, the ``os.exec*``,
``os.spawn*`` and ``os.posix_spawn*`` families and ``pty.spawn``. It inspects
every argv element and every shell token, so ``sh -c "claude ..."``,
``env claude`` and ``cd x && ~/.local/bin/claude`` are caught. It also points
the CLIs' config dirs at an empty tmp dir, so even a bypass finds no login.
Tests marked ``integration`` are exempt.

Env vars read by the fakes: ``FAKE_CLI_SCRIPT`` (fixture path or name, see
``fakes/fixtures``) and ``FAKE_CLI_LOG`` (file that gets one JSON line per call).
"""

import contextlib
import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest

FAKES_DIR = Path(__file__).parent / "fakes"
FAKES_BIN = FAKES_DIR / "bin"
FIXTURES_DIR = FAKES_DIR / "fixtures"
CLI_NAMES = frozenset({"claude", "grok", "codex"})

_SPLIT = re.compile(r"[\s;&|()<>`'\"{}=]+")


class RealCLIBlocked(RuntimeError):
    """A test tried to execute a real claude/grok/codex binary."""


def _fs(value):
    return os.fsdecode(value) if isinstance(value, (str, bytes, os.PathLike)) else str(value)


def _tokens(text):
    """Shell-ish tokens of ``text``: shlex first, plus a split on shell operators.

    The operator split always runs too, so quoting tricks or an unbalanced quote
    (where shlex raises) cannot hide a token.
    """
    out = set(_SPLIT.split(text))
    with contextlib.suppress(ValueError):
        out.update(shlex.split(text))
    return [t for t in out if t]


def _search_path(env):
    if isinstance(env, Mapping):
        for key in ("PATH", b"PATH"):
            if key in env:
                return _fs(env[key])
    return os.environ.get("PATH", os.defpath)


def _is_fake(token, search_path):
    if "/" in token or token.startswith("~"):
        path = Path(os.path.expandvars(token)).expanduser()
        if path.is_dir():
            return True  # a directory named like a CLI is not executed
        resolved = path
    else:
        found = shutil.which(token, path=search_path)
        if found is None:
            return False
        resolved = Path(found)
    return resolved.resolve().parent == FAKES_BIN.resolve()


def check_command(args, executable=None, shell=False, env=None, skip_argv0=False):
    """Raise RealCLIBlocked unless every CLI-named target in ``args`` is a fake.

    ``executable`` is checked too. ``env`` is the env that will be passed to the
    child (its PATH resolves bare names; default is ``os.environ``). With
    ``skip_argv0`` (exec/spawn style) ``args[0]`` is just the process name.
    """
    elements = []
    if executable is not None:
        elements.append(_fs(executable))
    if isinstance(args, (str, bytes, os.PathLike)):
        elements.append(_fs(args))
    else:
        items = list(args)
        if skip_argv0 and executable is not None:
            items = items[1:]
        elements.extend(_fs(a) for a in items)
    search_path = _search_path(env)
    for element in elements:
        for token in [element, *_tokens(element)]:
            if Path(token.rstrip("/")).name in CLI_NAMES and not _is_fake(token, search_path):
                raise RealCLIBlocked(f"test tried to run a real CLI: {token!r}")


def _exec_args(name, a):
    """Pull (file, argv, env) out of the positional args of an os exec/spawn call."""
    if name.startswith("posix_spawn"):
        rest = a[1:]
        return a[0], list(rest[0]), (rest[1] if len(rest) > 1 else None)
    offset = 1 if name.startswith("spawn") else 0
    file, rest = a[offset], a[offset + 1 :]
    suffix = name.removeprefix("exec").removeprefix("spawn")
    env = None
    if suffix.startswith("l"):
        argv = list(rest)
        if "e" in suffix and argv:
            env = argv.pop()
    else:
        argv = list(rest[0]) if rest else []
        if "e" in suffix and len(rest) > 1:
            env = rest[1]
    return file, argv, env


_EXEC_NAMES = [
    f"{kind}{variant}"
    for kind in ("exec", "spawn")
    for variant in ("v", "ve", "vp", "vpe", "l", "le", "lp", "lpe")
] + ["posix_spawn", "posix_spawnp"]


def install(monkeypatch, config_root=None):
    """Activate the sandbox on ``monkeypatch`` (undone at teardown)."""
    monkeypatch.setenv("PATH", f"{FAKES_BIN}{os.pathsep}{os.environ.get('PATH', '')}")
    if config_root is not None:
        # Even if a bypass reaches a real binary, it finds an empty config dir (no login).
        # GROK_HOME: ~/.grok/docs/user-guide/05-configuration.md ("Override config directory").
        for var in ("CLAUDE_CONFIG_DIR", "GROK_HOME"):
            d = Path(config_root) / var.lower()
            d.mkdir(parents=True, exist_ok=True)
            monkeypatch.setenv(var, str(d))

    real_init = subprocess.Popen.__init__

    def guarded_init(self, args, *a, **kw):
        check_command(args, kw.get("executable"), kw.get("shell", False), kw.get("env"))
        return real_init(self, args, *a, **kw)

    monkeypatch.setattr(subprocess.Popen, "__init__", guarded_init)
    real_system = os.system

    def guarded_system(command):
        check_command(command, shell=True)
        return real_system(command)

    monkeypatch.setattr(os, "system", guarded_system)

    def make_guard(name, real):
        def guarded(*a, **kw):
            file, argv, env = _exec_args(name, a)
            check_command(argv, executable=file, env=env, skip_argv0=True)
            return real(*a, **kw)

        guarded.__name__ = name
        return guarded

    for name in _EXEC_NAMES:
        if hasattr(os, name):
            monkeypatch.setattr(os, name, make_guard(name, getattr(os, name)))

    import pty

    real_pty_spawn = pty.spawn

    def guarded_pty_spawn(argv, *a, **kw):
        check_command(argv)
        return real_pty_spawn(argv, *a, **kw)

    monkeypatch.setattr(pty, "spawn", guarded_pty_spawn)


@pytest.fixture(autouse=True)
def _cli_sandbox(request, monkeypatch, tmp_path_factory):
    if request.node.get_closest_marker("integration"):
        return
    install(monkeypatch, tmp_path_factory.mktemp("cli-home"))
