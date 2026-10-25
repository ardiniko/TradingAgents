"""Where the fork keeps its state: one helper for the lock, the X cache and the scans."""

from __future__ import annotations

import os
from pathlib import Path


def fork_home() -> Path:
    """``TRADINGAGENTS_FORK_HOME`` or ``~/.tradingagents/fork``."""
    configured = os.environ.get("TRADINGAGENTS_FORK_HOME", "").strip()
    return Path(configured).expanduser() if configured else Path.home() / ".tradingagents" / "fork"
