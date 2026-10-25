"""T4.9: the integration directory's autouse fixture keeps live tests out of the real fork home.

These two tests are unit-level on purpose (they run in the default suite): the fixture is autouse for the
whole directory, so a test living here sees the same environment a live test would.
"""

import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REAL_ENV = {k: os.environ.get(k) for k in ("TRADINGAGENTS_FORK_DB", "TRADINGAGENTS_FORK_HOME")}


def test_fork_env_points_into_the_tests_tmp_dir(tmp_path):
    assert Path(os.environ["TRADINGAGENTS_FORK_DB"]) == tmp_path / "decisions.db"
    assert Path(os.environ["TRADINGAGENTS_FORK_HOME"]) == tmp_path / "fork_home"
    from tradingagents.fork import paths
    assert paths.fork_home() == tmp_path / "fork_home"
    assert ".tradingagents" not in str(paths.fork_home())


@pytest.mark.real_fork_home
def test_opt_in_marker_leaves_the_environment_alone():
    for key, value in REAL_ENV.items():
        assert os.environ.get(key) == value
