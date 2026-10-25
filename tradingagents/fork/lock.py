"""Global run lock: one scan / daily / analysis job at a time (``<fork home>/run.lock``).

``fcntl.flock`` on a file the process keeps open: non-blocking, so a second holder fails
fast with ``AlreadyRunning``; the kernel drops the lock when the process exits or dies, so a
crash never leaves a stale lock. The descriptor is not inheritable (PEP 446), so child
processes such as a spawned analysis do not keep the lock alive.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
from collections.abc import Iterator
from pathlib import Path


class AlreadyRunning(RuntimeError):
    """Another tradingagents job holds the run lock."""


def fork_home() -> Path:
    """``TRADINGAGENTS_FORK_HOME`` or ``~/.tradingagents/fork``."""
    configured = os.environ.get("TRADINGAGENTS_FORK_HOME", "").strip()
    return Path(configured).expanduser() if configured else Path.home() / ".tradingagents" / "fork"


@contextlib.contextmanager
def run_lock(home: str | os.PathLike | None = None) -> Iterator[Path]:
    """Hold ``<home>/run.lock`` for the ``with`` block; raise ``AlreadyRunning`` if taken."""
    root = Path(home) if home is not None else fork_home()
    root.mkdir(parents=True, exist_ok=True)
    path = root / "run.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AlreadyRunning(f"another tradingagents job is running ({path})") from None
        with contextlib.suppress(OSError):  # informational only
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode())
        yield path
    finally:
        os.close(fd)  # closing drops the flock
