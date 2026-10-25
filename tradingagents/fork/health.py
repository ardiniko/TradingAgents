"""Health snapshot: ``doctor`` before the daily run, stored for the dashboard.

``snapshot()`` runs ``doctor.collect()`` (scrubbed child env, no credential files read), keeps only
whitelisted fields and writes them to the store. Nothing free-form from the doctor output is ever
persisted: versions, dates, categories and env-var names are validated against fixed shapes
(MISTAKES #19), so a token or e-mail in a stub or a CLI message cannot reach the DB. It never raises.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import sqlite3
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tradingagents.fork import doctor, store
from tradingagents.fork.paths import fork_home

GROK_EXPIRY_SOON = timedelta(hours=48)
DEFAULT_MAX_AGE_MINUTES = 60
PROVIDERS = doctor.PROVIDERS
_VERSION = re.compile(r"^\d+(?:\.\d+){1,3}$")
_CATEGORIES = frozenset({
    "cli_missing", "cli_error", "timeout", "not_logged_in", "not_subscription", "unparseable", "expired",
    "api_key_in_use", "unreachable", "refresh_failed", "live_failed", "doctor_error", "store_error",
})
_WARNING_CATEGORIES = frozenset(
    {"api_key_in_environment", "untested_cli_version", "grok_reauth_recommended"})


@dataclass(frozen=True)
class SubscriptionHealth:
    ok: bool
    logged_in: bool
    version: str | None = None
    expires_at: str | None = None
    error_category: str | None = None
    live: str | None = None   # "ok" | "failed" | "skipped" | None (not requested)


@dataclass(frozen=True)
class HealthSnapshot:
    taken_at: str
    overall_ok: bool
    subscriptions: dict[str, SubscriptionHealth] = field(default_factory=dict)
    grok_expires_soon: bool = False
    warnings: list[dict] = field(default_factory=list)
    run_lock_held: bool = False
    last_daily_run_at: str | None = None
    error_category: str | None = None   # set when the doctor itself failed


# --- sanitising ----------------------------------------------------------------------------

def _category(value: object) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) and value in _CATEGORIES else "other"


def _version(value: object) -> str | None:
    return value if isinstance(value, str) and _VERSION.match(value) else None


def _iso(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).isoformat(timespec="seconds")
    except ValueError:
        return None


def _live(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    return value if value in ("ok", "failed") else "skipped"


def _subscription(row: object) -> SubscriptionHealth:
    row = row if isinstance(row, dict) else {}
    logged_in = row.get("logged_in") is True
    category, live = _category(row.get("error_category")), _live(row.get("live"))
    return SubscriptionHealth(ok=logged_in and category is None and live != "failed", logged_in=logged_in,
                              version=_version(row.get("version")), expires_at=_iso(row.get("expires_at")),
                              error_category=category, live=live)


def _warnings(raw: object) -> list[dict]:
    out: list[dict] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict) or item.get("category") not in _WARNING_CATEGORIES:
            continue
        if item["category"] == "api_key_in_environment":
            names = [n for n in item.get("names") or [] if n in doctor.WATCHED_VARS]
            out.append({"category": "api_key_in_environment", "names": names})
        elif item["category"] == "grok_reauth_recommended":
            out.append({"category": "grok_reauth_recommended", "since": _iso(item.get("since")),
                        "action": "run `grok login`"})
        else:
            name = item.get("name")
            out.append({"category": "untested_cli_version", "name": name if name in PROVIDERS else "unknown",
                        "version": _version(item.get("version")) or "unknown"})
    return out


def _parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _expires_soon(grok: SubscriptionHealth | None, now: datetime) -> bool:
    if grok is None or not grok.expires_at:
        return False
    return _parse_time(grok.expires_at) - now <= GROK_EXPIRY_SOON


# --- run lock probe ------------------------------------------------------------------------

def _flock_held_per_proc(path: Path) -> bool | None:
    """Read-only: does ``/proc/locks`` list an exclusive flock on ``path``'s inode? None if unknown."""
    try:
        st = path.stat()
        text = Path("/proc/locks").read_text()
    except OSError:
        return None
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 6 or "FLOCK" not in parts or "WRITE" not in parts:
            continue
        try:
            major, minor, inode = parts[5].split(":")
            if int(inode) == st.st_ino and (int(major, 16), int(minor, 16)) == (
                    os.major(st.st_dev), os.minor(st.st_dev)):
                return True
        except ValueError:
            continue
    return False


def run_lock_held(home: str | os.PathLike | None = None) -> bool:
    """Is the fork run lock held right now? Never takes it, never creates it.

    Primary check reads ``/proc/locks`` (no lock operation at all, so a daily starting at that
    instant cannot be refused). Without it, falls back to a shared non-blocking flock on a separate fd.
    """
    path = (Path(home) if home is not None else fork_home()) / "run.lock"
    if not path.exists():
        return False
    held = _flock_held_per_proc(path)
    if held is not None:
        return held
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return False
        return False
    finally:
        os.close(fd)   # closing drops the probe's shared lock


# --- snapshot ------------------------------------------------------------------------------

def _last_daily(conn: sqlite3.Connection) -> str | None:
    runs = store.recent_runs(conn, 1, kind="daily")
    return runs[0].started_at if runs else None


def _payload(snap: HealthSnapshot) -> dict:
    return {"ok": snap.overall_ok, "subscriptions": {k: asdict(v) for k, v in snap.subscriptions.items()},
            "grok_expires_soon": snap.grok_expires_soon, "warnings": snap.warnings,
            "run_lock_held": snap.run_lock_held, "last_daily_run_at": snap.last_daily_run_at,
            "error_category": snap.error_category}


def _from_payload(taken_at: str, ok: bool, payload: dict) -> HealthSnapshot:
    subs = {name: SubscriptionHealth(**row) for name, row in (payload.get("subscriptions") or {}).items()}
    return HealthSnapshot(taken_at=taken_at, overall_ok=ok, subscriptions=subs,
                          grok_expires_soon=bool(payload.get("grok_expires_soon")),
                          warnings=list(payload.get("warnings") or []),
                          run_lock_held=bool(payload.get("run_lock_held")),
                          last_daily_run_at=payload.get("last_daily_run_at"),
                          error_category=payload.get("error_category"))


def snapshot(conn: sqlite3.Connection | None = None, *, live: bool = False, now: datetime | None = None,
             collector: Callable[..., dict] | None = None) -> HealthSnapshot:
    """Run the doctor, store a sanitised summary, return it. Never raises."""
    now = now or datetime.now(UTC)
    own = conn is None
    try:
        if own:
            conn = store.connect()
        return _snapshot(conn, live, now, collector)
    except Exception:   # even an unreadable store must not stop a daily run
        return HealthSnapshot(taken_at=now.strftime("%Y-%m-%dT%H:%M:%S"), overall_ok=False,
                              error_category="store_error")
    finally:
        if own and conn is not None:
            with contextlib.suppress(Exception):
                conn.close()


def _snapshot(conn: sqlite3.Connection, live: bool, now: datetime,
              collector: Callable[..., dict] | None) -> HealthSnapshot:
    error = None
    subs: dict[str, SubscriptionHealth] = {}
    warnings: list[dict] = []
    ok = False
    try:
        report = (collector or doctor.collect)(live=live)
        raw = report.get("subscriptions") if isinstance(report, dict) else None
        if not isinstance(raw, dict):
            raise ValueError("unexpected doctor report")
        subs = {name: _subscription(raw[name]) for name in PROVIDERS if name in raw}
        warnings = _warnings(report.get("warnings"))
        ok = bool(report.get("ok")) and bool(subs) and all(s.ok for s in subs.values())
    except Exception:   # category only; the message may carry anything
        error = "doctor_error"
    try:
        locked = run_lock_held()
    except Exception:
        locked = False
    try:
        last_daily = _last_daily(conn)
    except Exception:
        last_daily = None
    snap = HealthSnapshot(taken_at=now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S"), overall_ok=ok,
                          subscriptions=subs, grok_expires_soon=_expires_soon(subs.get("grok"), now),
                          warnings=warnings, run_lock_held=locked, last_daily_run_at=last_daily,
                          error_category=error)
    try:
        store.add_health_snapshot(conn, _payload(snap), ok=snap.overall_ok, taken_at=snap.taken_at)
    except Exception:
        return HealthSnapshot(**{**asdict(snap), "subscriptions": subs, "error_category": error or "store_error"})
    return snap


def latest(conn: sqlite3.Connection) -> HealthSnapshot | None:
    """Newest stored snapshot; lock state and last daily run are re-read fresh for the dashboard."""
    row = store.latest_health(conn)
    if row is None:
        return None
    snap = _from_payload(row.taken_at, row.ok, row.payload)
    fresh = {"run_lock_held": False, "last_daily_run_at": snap.last_daily_run_at}
    with contextlib.suppress(Exception):
        fresh["run_lock_held"] = run_lock_held()
    with contextlib.suppress(Exception):
        fresh["last_daily_run_at"] = _last_daily(conn)
    return HealthSnapshot(**{**asdict(snap), "subscriptions": snap.subscriptions, **fresh})


def is_stale(snap: HealthSnapshot | None, max_age_minutes: float = DEFAULT_MAX_AGE_MINUTES,
             now: datetime | None = None) -> bool:
    """True when there is no snapshot or it is older than ``max_age_minutes``."""
    if snap is None:
        return True
    try:
        age = (now or datetime.now(UTC)) - _parse_time(snap.taken_at)
    except ValueError:
        return True
    return age > timedelta(minutes=max_age_minutes)
