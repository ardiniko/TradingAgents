"""T3.9: traceback locals, SIGTERM handling in the analysis CLI entry, DB backup before migration."""

from __future__ import annotations

import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from tradingagents.fork.store import db

ROOT = Path(__file__).resolve().parents[2]
SECRET = "sk-FAKE-SECRET-LOCAL-12345"


_BOOM = """
import sys
from cli.main import app

if %s:
    app.pretty_exceptions_show_locals = True  # negative control: proves the probe can see locals

@app.command("t39-boom")
def boom() -> None:
    api_key = "%s"
    raise RuntimeError("boom")

sys.argv = ["tradingagents", "t39-boom"]
app()
"""


def _boom(control: bool) -> str:
    p = subprocess.run(
        [sys.executable, "-c", _BOOM % (control, SECRET)], cwd=ROOT, capture_output=True, text=True, timeout=60
    )
    assert p.returncode != 0
    assert "boom" in p.stdout + p.stderr
    return p.stdout + p.stderr


def test_typer_app_hides_locals():
    from cli.main import app

    assert app.pretty_exceptions_show_locals is False
    assert SECRET not in _boom(False)


def test_probe_sees_locals_when_enabled():
    assert SECRET in _boom(True)


_CHILD = """
import runpy, sys, time
import typer

def fake_call(self, *a, **k):
    api_key = "@SECRET@"
    print("ready", flush=True)
    time.sleep(60)

typer.Typer.__call__ = fake_call
sys.argv = ["cli.main"]
runpy.run_module("cli.main", run_name="__main__")
""".replace("@SECRET@", SECRET)


def test_sigterm_in_cli_entry_exits_promptly():
    p = subprocess.Popen(
        [sys.executable, "-c", _CHILD], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    assert p.stdout.readline().strip() == "ready"
    start = time.monotonic()
    p.send_signal(signal.SIGTERM)
    _, err = p.communicate(timeout=15)
    assert time.monotonic() - start < 10
    assert p.returncode != 0
    assert "KeyboardInterrupt" in err
    assert SECRET not in err


# --- DB backup before migration -------------------------------------------------------------


def _fake_migrations(tmp_path, monkeypatch, with_second: bool):
    mdir = tmp_path / "migrations"
    mdir.mkdir(exist_ok=True)
    (mdir / "0001_init.sql").write_text((db.MIGRATIONS_DIR / "0001_init.sql").read_text())
    if with_second:
        (mdir / "0002_extra.sql").write_text("CREATE TABLE extra (id INTEGER PRIMARY KEY);\n")
    monkeypatch.setattr(db, "MIGRATIONS_DIR", mdir)


def test_fresh_db_makes_no_backup(tmp_path, monkeypatch):
    _fake_migrations(tmp_path, monkeypatch, with_second=True)
    path = tmp_path / "decisions.db"
    conn = db.connect(path)
    assert db.schema_version(conn) == 2
    assert list(tmp_path.glob("*.bak")) == []


def test_backup_before_newer_migration_and_idempotent(tmp_path, monkeypatch):
    _fake_migrations(tmp_path, monkeypatch, with_second=False)
    path = tmp_path / "decisions.db"
    db.connect(path).close()
    assert list(tmp_path.glob("*.bak")) == []

    _fake_migrations(tmp_path, monkeypatch, with_second=True)
    conn = db.connect(path)
    assert db.schema_version(conn) == 2
    bak = tmp_path / "decisions.db.v1.bak"
    assert bak.exists()
    old = sqlite3.connect(bak)
    try:
        assert old.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 1
        assert old.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not old.execute("SELECT 1 FROM sqlite_master WHERE name='extra'").fetchone()
    finally:
        old.close()

    mtime = bak.stat().st_mtime_ns
    db.connect(path).close()
    assert sorted(p.name for p in tmp_path.glob("*.bak")) == ["decisions.db.v1.bak"]
    assert bak.stat().st_mtime_ns == mtime


def test_keeps_at_most_three_backups(tmp_path, monkeypatch):
    path = tmp_path / "decisions.db"
    _fake_migrations(tmp_path, monkeypatch, with_second=False)
    db.connect(path).close()
    mdir = tmp_path / "migrations"
    for n in range(2, 7):
        (mdir / f"{n:04d}_m{n}.sql").write_text(f"CREATE TABLE m{n} (id INTEGER);\n")
        db.connect(path).close()
    names = sorted(p.name for p in tmp_path.glob("*.bak"))
    assert names == ["decisions.db.v3.bak", "decisions.db.v4.bak", "decisions.db.v5.bak"]
