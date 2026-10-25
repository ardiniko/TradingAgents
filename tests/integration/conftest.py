"""Integration tests never write into the owner's real fork home (``~/.tradingagents/fork``).

Every test in this directory runs with ``TRADINGAGENTS_FORK_DB`` and ``TRADINGAGENTS_FORK_HOME`` pointing at
its own tmp dir, so a live smoke/X test cannot add a row to the real ``decisions.db``. A test that truly
needs the real home opts in with ``@pytest.mark.real_fork_home``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

OPT_IN_MARKER = "real_fork_home"


def pytest_configure(config):
    config.addinivalue_line(
        "markers", f"{OPT_IN_MARKER}: integration test that may use the real ~/.tradingagents/fork")


def isolation_env(base: Path) -> dict[str, str]:
    return {"TRADINGAGENTS_FORK_DB": str(base / "decisions.db"),
            "TRADINGAGENTS_FORK_HOME": str(base / "fork_home")}


@pytest.fixture(autouse=True)
def _isolated_fork_home(request, tmp_path, monkeypatch):
    if request.node.get_closest_marker(OPT_IN_MARKER):
        return
    for key, value in isolation_env(tmp_path).items():
        monkeypatch.setenv(key, value)
