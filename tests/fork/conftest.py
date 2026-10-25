"""Fork runs record into the decision DB (T3.2): keep it out of the user's home.

Some e2e-marked tests live here too (test_cli_usage, test_fallback, test_sentiment_hook).
"""

import pytest


@pytest.fixture(autouse=True)
def _own_decision_db(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_FORK_DB", str(tmp_path / "decisions.db"))
    monkeypatch.setenv("TRADINGAGENTS_FORK_HOME", str(tmp_path / "fork_home"))
