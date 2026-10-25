"""T3.3 health snapshot: stubbed doctor, tmp DB, no real CLIs."""

import fcntl
import json
import os
from datetime import UTC, datetime, timedelta

import pytest

from tradingagents.fork import health, store
from tradingagents.fork.lock import run_lock

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def fork_home(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_FORK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TRADINGAGENTS_FORK_DB", str(tmp_path / "decisions.db"))
    return tmp_path / "home"


@pytest.fixture
def conn():
    c = store.connect()
    yield c
    c.close()


def row(**kw):
    base = {"cli_path": "/usr/bin/x", "version": "1.0.70", "logged_in": True, "expires_at": None,
            "error_category": None}
    return {**base, **kw}


def report(grok=None, ok=True, warnings=None):
    return {"ok": ok, "warnings": warnings or [],
            "subscriptions": {"chatgpt": row(version=None), "claude": row(version="2.1.310"),
                              "grok": grok or row(expires_at=(NOW + timedelta(days=5)).isoformat())}}


def stub(rep):
    return lambda live=False: rep


def test_snapshot_stores_and_summarises(conn):
    snap = health.snapshot(conn, now=NOW, collector=stub(report()))
    assert snap.overall_ok and snap.grok_expires_soon is False and snap.error_category is None
    assert snap.subscriptions["grok"].ok and snap.subscriptions["claude"].version == "2.1.310"
    stored = store.latest_health(conn)
    assert stored.ok and set(stored.payload["subscriptions"]) == {"chatgpt", "claude", "grok"}
    assert stored.taken_at == "2026-10-26T12:00:00"


def test_grok_expiry_within_48h_flagged(conn):
    soon = row(expires_at=(NOW + timedelta(hours=47)).isoformat())
    assert health.snapshot(conn, now=NOW, collector=stub(report(grok=soon))).grok_expires_soon is True
    later = row(expires_at=(NOW + timedelta(hours=49)).isoformat())
    assert health.snapshot(conn, now=NOW, collector=stub(report(grok=later))).grok_expires_soon is False


def test_invalid_grok_login_is_not_ok_without_raising(conn):
    bad = row(logged_in=False, error_category="expired", expires_at=(NOW - timedelta(days=1)).isoformat())
    snap = health.snapshot(conn, now=NOW, collector=stub(report(grok=bad, ok=False)))
    assert snap.subscriptions["grok"].ok is False
    assert snap.subscriptions["grok"].error_category == "expired"
    assert snap.overall_ok is False and snap.grok_expires_soon is True


def test_doctor_exception_yields_error_snapshot(conn):
    def boom(live=False):
        raise RuntimeError("sk-ant-SECRETSECRETSECRET me@example.com")

    snap = health.snapshot(conn, now=NOW, collector=boom)
    assert snap.error_category == "doctor_error" and snap.overall_ok is False
    stored = store.latest_health(conn)
    assert stored is not None and not stored.ok
    assert "SECRET" not in json.dumps(stored.payload) and "example.com" not in json.dumps(stored.payload)


def test_no_tokens_or_emails_stored(conn):
    dirty = report(
        grok=row(version="sk-ant-api03-AAAAAAAA", error_category="me@example.com wrote eyJhbGciOi.x.y",
                 expires_at="user@example.com", logged_in=False),
        ok=False,
        warnings=[{"category": "api_key_in_environment", "names": ["XAI_API_KEY", "sk-live-TOKEN123"]},
                  {"category": "untested_cli_version", "name": "grok", "version": "bearer abc@d.com"},
                  {"category": "weird tok@en.com", "names": []}])
    dirty["subscriptions"]["claude"]["cli_path"] = "/home/me@example.com/claude"
    dirty["subscriptions"]["claude"]["live"] = "failed: token=abc123"
    health.snapshot(conn, now=NOW, collector=stub(dirty))
    blob = json.dumps(store.latest_health(conn).payload)
    for needle in ("sk-ant", "sk-live", "@", "eyJ", "token=", "bearer", "TOKEN123", "/home"):
        assert needle not in blob, needle
    assert "XAI_API_KEY" in blob


def test_warnings_carry_categories_and_names_only(conn):
    warns = [{"category": "api_key_in_environment", "names": ["XAI_API_KEY"]},
             {"category": "untested_cli_version", "name": "grok", "version": "1.0.99"}]
    snap = health.snapshot(conn, now=NOW, collector=stub(report(warnings=warns)))
    assert snap.warnings == warns


def test_live_flag_forwarded(conn):
    seen = []

    def collector(live=False):
        seen.append(live)
        return report()

    health.snapshot(conn, live=True, now=NOW, collector=collector)
    assert seen == [True]


def test_opens_default_store_when_conn_none(tmp_path):
    health.snapshot(None, now=NOW, collector=stub(report()))
    c = store.connect()
    try:
        assert store.latest_health(c) is not None
    finally:
        c.close()


def test_run_lock_probe_sees_holder_without_disturbing(fork_home):
    assert health.run_lock_held() is False
    with run_lock():
        assert health.run_lock_held() is True
        assert health.run_lock_held() is True
    assert health.run_lock_held() is False
    # probing never created a stale lock holder: a real lock still succeeds
    with run_lock():
        pass


def test_run_lock_probe_does_not_hold_a_lock(fork_home):
    fork_home.mkdir(parents=True)
    path = fork_home / "run.lock"
    path.write_text("")
    health.run_lock_held()
    fd = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)   # would raise if the probe leaked a lock
    finally:
        os.close(fd)


def test_snapshot_reports_lock_and_last_daily(conn):
    run = store.start_run(conn, "daily", "timer", started_at="2026-10-25T08:00:00")
    store.start_run(conn, "scan", "cli", started_at="2026-10-26T08:00:00")
    with run_lock():
        snap = health.snapshot(conn, now=NOW, collector=stub(report()))
    assert run and snap.run_lock_held is True
    assert snap.last_daily_run_at == "2026-10-25T08:00:00"
    assert health.snapshot(conn, now=NOW, collector=stub(report())).run_lock_held is False


def test_latest_and_staleness(conn):
    assert health.latest(conn) is None and health.is_stale(None)
    health.snapshot(conn, now=NOW, collector=stub(report()))
    snap = health.latest(conn)
    assert snap.overall_ok and snap.subscriptions["claude"].ok and snap.taken_at == "2026-10-26T12:00:00"
    assert not health.is_stale(snap, max_age_minutes=30, now=NOW + timedelta(minutes=29))
    assert health.is_stale(snap, max_age_minutes=30, now=NOW + timedelta(minutes=31))


def test_default_collector_is_doctor_collect(conn, monkeypatch):
    from tradingagents.fork import doctor

    monkeypatch.setattr(doctor, "collect", lambda live=False: report())
    assert health.snapshot(conn, now=NOW).overall_ok
