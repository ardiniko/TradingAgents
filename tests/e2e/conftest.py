"""E2E runs with the fork on record into the decision DB: keep it out of the user's home."""

import pytest


@pytest.fixture(autouse=True)
def _own_decision_db(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_FORK_DB", str(tmp_path / "decisions.db"))
    monkeypatch.setenv("TRADINGAGENTS_FORK_HOME", str(tmp_path / "fork_home"))
