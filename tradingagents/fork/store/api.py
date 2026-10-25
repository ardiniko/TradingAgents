"""Typed read/write API over the decision log.

Every function takes an open connection (``store.connect()``) first. Writes validate their
JSON payloads (dict/list of JSON-safe values, or a pydantic model) and only accept fixed
error categories, never raw CLI text (MISTAKES #19). Text fields are stored as-is; the
renderer must escape them.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any

from .db import now_iso, transaction
from .models import (
    JOB_STATUSES,
    JOB_TERMINAL,
    Decision,
    Digest,
    HealthSnapshot,
    Job,
    RetailPayload,
    RoleCall,
    Run,
    RunDetail,
    Scan,
    Settlement,
    UsageDay,
    XPayload,
)

_CATEGORY = re.compile(r"^[a-z0-9_]{1,40}$")


# --- validation helpers -----------------------------------------------------------------

def _plain(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return value


def _json(value: Any, *, kinds: tuple[type, ...] = (dict, list), nullable: bool = True) -> str | None:
    """Serialise a JSON column value; reject anything that isn't a structured, JSON-safe payload."""
    value = _plain(value)
    if value is None:
        if nullable:
            return None
        raise ValueError("JSON column cannot be null")
    if not isinstance(value, kinds):
        raise TypeError(f"JSON column expects {'/'.join(k.__name__ for k in kinds)}, got {type(value).__name__}")
    return json.dumps(value, sort_keys=True, allow_nan=False)


def _category(value: str | None) -> str | None:
    if value is not None and not _CATEGORY.match(value):
        raise ValueError("error_category must be a fixed snake_case category, not free text")
    return value


def _one(conn: sqlite3.Connection, cls, sql: str, args: Sequence = ()):
    row = conn.execute(sql, args).fetchone()
    return cls.from_row(row) if row else None


def _all(conn: sqlite3.Connection, cls, sql: str, args: Sequence = ()) -> list:
    return [cls.from_row(row) for row in conn.execute(sql, args).fetchall()]


# --- runs ---------------------------------------------------------------------------------

def start_run(conn: sqlite3.Connection, kind: str, trigger: str, *, fork_version: str | None = None,
              upstream_version: str | None = None, notes: Mapping | None = None,
              started_at: str | None = None) -> int:
    cur = conn.execute(
        "INSERT INTO runs (kind, started_at, status, trigger, fork_version, upstream_version, notes) "
        "VALUES (?, ?, 'running', ?, ?, ?, ?)",
        (kind, started_at or now_iso(), trigger, fork_version, upstream_version,
         _json(dict(notes) if notes is not None else None, kinds=(dict,))),
    )
    return cur.lastrowid


def finish_run(conn: sqlite3.Connection, run_id: int, status: str, *, error_category: str | None = None,
               notes: Mapping | None = None, finished_at: str | None = None) -> None:
    """Close a run. ``notes`` (when given) replaces the stored notes."""
    if status == "running":
        raise ValueError("finish_run needs a final status")
    sets = "status = ?, finished_at = ?, error_category = ?"
    args: list[Any] = [status, finished_at or now_iso(), _category(error_category)]
    if notes is not None:
        sets += ", notes = ?"
        args.append(_json(dict(notes), kinds=(dict,)))
    cur = conn.execute(f"UPDATE runs SET {sets} WHERE id = ?", [*args, run_id])
    if cur.rowcount != 1:
        raise LookupError(f"no run {run_id}")


# --- decisions / settlements (append-only) ------------------------------------------------

def add_decision(conn: sqlite3.Connection, *, run_id: int, ticker: str, trade_date: str, rating: str,
                 thesis: str | None = None, asset_class: str | None = None, report_path: str | None = None,
                 inputs_hash: str | None = None, degraded_flags: Iterable[str] = (), shadow: bool = False,
                 role_map: Mapping | None = None, decided_at: str | None = None) -> int:
    cur = conn.execute(
        "INSERT INTO decisions (run_id, ticker, asset_class, trade_date, decided_at, rating, thesis, "
        "report_path, inputs_hash, degraded_flags, shadow, role_map) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (run_id, ticker, asset_class, str(trade_date), decided_at or now_iso(), rating, thesis, report_path,
         inputs_hash, _json(list(degraded_flags), nullable=False), int(bool(shadow)),
         _json(dict(role_map) if role_map is not None else None, kinds=(dict,))),
    )
    return cur.lastrowid


def add_settlement(conn: sqlite3.Connection, *, decision_id: int, horizon_days: int,
                   close_at_decision: float | None = None, close_at_horizon: float | None = None,
                   ret: float | None = None, bench_ticker: str | None = None, bench_ret: float | None = None,
                   excess: float | None = None, hit: bool | None = None, settled_at: str | None = None) -> int:
    """One score per (decision, horizon); a second insert for the same pair raises IntegrityError."""
    cur = conn.execute(
        "INSERT INTO settlements (decision_id, horizon_days, settled_at, close_at_decision, close_at_horizon, "
        "ret, bench_ticker, bench_ret, excess, hit) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (decision_id, horizon_days, settled_at or now_iso(), close_at_decision, close_at_horizon, ret,
         bench_ticker, bench_ret, excess, None if hit is None else int(bool(hit))),
    )
    return cur.lastrowid


# --- per-run satellites -------------------------------------------------------------------

def add_role_calls(conn: sqlite3.Connection, run_id: int, usage: Mapping, *, decision_id: int | None = None,
                   ticker: str | None = None, efforts: Mapping[str, str] | None = None) -> int:
    """Store a ``fork_usage.json`` dict: one row per (role, provider) so fallbacks stay visible.

    Returns the number of rows written. ``efforts`` maps role -> effort label when known.
    """
    ticker = ticker or usage.get("ticker")
    efforts = efforts or {}
    rows = []
    for role, entry in (usage.get("roles") or {}).items():
        parts = entry.get("by_provider") or {entry.get("provider") or "": entry}
        for provider, part in parts.items():
            final = provider == entry.get("provider")
            rows.append((
                run_id, decision_id, ticker, role, provider or None, part.get("model") or entry.get("model"),
                efforts.get(role), int(part.get("calls", 0)), int(part.get("failures", 0)),
                int(part.get("input_tokens", 0)), int(part.get("output_tokens", 0)), int(part.get("wall_ms", 0)),
                entry.get("fallback_from") if final else None,
            ))
    with transaction(conn):
        conn.executemany(
            "INSERT INTO role_calls (run_id, decision_id, ticker, role, provider, model, effort, calls, failures, "
            "input_tokens, output_tokens, wall_ms, fallback_from) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    return len(rows)


def add_x_payload(conn: sqlite3.Connection, *, ticker: str, status: str, run_id: int | None = None,
                  trade_date: str | None = None, reason: str | None = None, cashtag: str | None = None,
                  payload: Any = None, usage: Any = None, fetched_at: str | None = None) -> int:
    """``payload`` is the validated XSentiment (model or dict); ``reason`` a fixed category, never CLI text."""
    cur = conn.execute(
        "INSERT INTO x_payloads (run_id, ticker, trade_date, fetched_at, status, reason, cashtag, payload, usage) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (run_id, ticker, trade_date, fetched_at or now_iso(), status, _category(reason), cashtag,
         _json(payload, kinds=(dict,)), _json(usage, kinds=(dict,))),
    )
    return cur.lastrowid


def add_retail_payload(conn: sqlite3.Connection, *, ticker: str, payload: Any, run_id: int | None = None,
                       trade_date: str | None = None, fetched_at: str | None = None) -> int:
    cur = conn.execute(
        "INSERT INTO retail_payloads (run_id, ticker, trade_date, fetched_at, payload) VALUES (?,?,?,?,?)",
        (run_id, ticker, trade_date, fetched_at or now_iso(), _json(payload, kinds=(dict,), nullable=False)),
    )
    return cur.lastrowid


def add_scan(conn: sqlite3.Connection, scan: Mapping, *, run_id: int | None = None, md_path: str | None = None,
             json_path: str | None = None, usage: Any = None, created_at: str | None = None) -> int:
    """Store a ``scan.run_scan()`` dict (``rows`` -> items, ``top`` -> top_n)."""
    cur = conn.execute(
        "INSERT INTO scans (run_id, created_at, top_n, degraded, degraded_reasons, sources, items, usage, "
        "md_path, json_path) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (run_id, created_at or scan.get("generated_at") or now_iso(), scan.get("top"),
         int(bool(scan.get("degraded"))), _json(scan.get("degraded_reasons") or {}, nullable=False),
         _json(scan.get("sources") or {}, nullable=False), _json(scan.get("rows") or [], nullable=False),
         _json(usage, kinds=(dict,)), md_path, json_path),
    )
    return cur.lastrowid


def add_health_snapshot(conn: sqlite3.Connection, payload: Mapping, *, ok: bool | None = None,
                        taken_at: str | None = None) -> int:
    """Store a ``doctor.collect()`` dict. ``ok`` defaults to the payload's own ``ok`` flag."""
    if ok is None:
        ok = bool(payload.get("ok"))
    cur = conn.execute(
        "INSERT INTO health_snapshots (taken_at, ok, payload) VALUES (?,?,?)",
        (taken_at or now_iso(), int(bool(ok)), _json(dict(payload), kinds=(dict,), nullable=False)),
    )
    return cur.lastrowid


def add_digest(conn: sqlite3.Connection, *, day: str, md_path: str | None = None, html_path: str | None = None,
               run_id: int | None = None, created_at: str | None = None) -> int:
    cur = conn.execute(
        "INSERT INTO digests (run_id, day, md_path, html_path, created_at) VALUES (?,?,?,?,?)",
        (run_id, day, md_path, html_path, created_at or now_iso()),
    )
    return cur.lastrowid


# --- jobs ---------------------------------------------------------------------------------

def enqueue_job(conn: sqlite3.Connection, kind: str, params: Mapping | None = None, *,
                log_path: str | None = None, created_at: str | None = None) -> int:
    cur = conn.execute(
        "INSERT INTO jobs (kind, params, status, created_at, log_path) VALUES (?, ?, 'queued', ?, ?)",
        (kind, _json(dict(params or {}), kinds=(dict,), nullable=False), created_at or now_iso(), log_path),
    )
    return cur.lastrowid


def claim_next_job(conn: sqlite3.Connection, *, pid: int | None = None, kind: str | None = None) -> Job | None:
    """Atomically move the oldest queued job to running (BEGIN IMMEDIATE); None when nothing is queued."""
    with transaction(conn):
        row = conn.execute(
            "SELECT id FROM jobs WHERE status = 'queued' AND (? IS NULL OR kind = ?) ORDER BY id LIMIT 1",
            (kind, kind),
        ).fetchone()
        if row is None:
            return None
        conn.execute("UPDATE jobs SET status = 'running', started_at = ?, pid = ? WHERE id = ?",
                     (now_iso(), pid, row["id"]))
        return _one(conn, Job, "SELECT * FROM jobs WHERE id = ?", (row["id"],))


_UNSET: Any = object()


def update_job(conn: sqlite3.Connection, job_id: int, *, status: str | None = None, run_id: Any = _UNSET,
               pid: Any = _UNSET, log_path: Any = _UNSET, error_category: Any = _UNSET) -> Job:
    """Update a job. A terminal status stamps ``finished_at`` and can't be left again."""
    if status is not None and status not in JOB_STATUSES:
        raise ValueError(f"bad job status {status!r}")
    with transaction(conn):
        job = _one(conn, Job, "SELECT * FROM jobs WHERE id = ?", (job_id,))
        if job is None:
            raise LookupError(f"no job {job_id}")
        if job.status in JOB_TERMINAL and status is not None and status != job.status:
            raise ValueError(f"job {job_id} is already {job.status}")
        sets: list[str] = []
        args: list[Any] = []
        for column, value in (("run_id", run_id), ("pid", pid), ("log_path", log_path),
                              ("error_category", error_category)):
            if value is not _UNSET:
                sets.append(f"{column} = ?")
                args.append(_category(value) if column == "error_category" else value)
        if status is not None:
            sets.append("status = ?")
            args.append(status)
            if status in JOB_TERMINAL and job.status not in JOB_TERMINAL:
                sets.append("finished_at = ?")
                args.append(now_iso())
            if status == "running" and job.started_at is None:
                sets.append("started_at = ?")
                args.append(now_iso())
        if sets:
            conn.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE id = ?", [*args, job_id])
        return _one(conn, Job, "SELECT * FROM jobs WHERE id = ?", (job_id,))


def list_jobs(conn: sqlite3.Connection, *, status: str | None = None, limit: int = 100) -> list[Job]:
    """Newest first."""
    return _all(conn, Job, "SELECT * FROM jobs WHERE (? IS NULL OR status = ?) ORDER BY id DESC LIMIT ?",
                (status, status, limit))


jobs = list_jobs


def get_job(conn: sqlite3.Connection, job_id: int) -> Job | None:
    return _one(conn, Job, "SELECT * FROM jobs WHERE id = ?", (job_id,))


# --- reads --------------------------------------------------------------------------------

def recent_runs(conn: sqlite3.Connection, limit: int = 20, *, kind: str | None = None,
                include_shadow: bool = False) -> list[Run]:
    """Newest first, each with its main-decision count (shadow rows only with ``include_shadow``)."""
    return _all(
        conn, Run,
        "SELECT r.*, (SELECT COUNT(*) FROM decisions d WHERE d.run_id = r.id AND (? OR d.shadow = 0)) AS n_decisions "
        "FROM runs r WHERE (? IS NULL OR r.kind = ?) ORDER BY r.started_at DESC, r.id DESC LIMIT ?",
        (int(include_shadow), kind, kind, limit),
    )


def run_detail(conn: sqlite3.Connection, run_id: int, *, include_shadow: bool = False) -> RunDetail | None:
    """A run with everything attached; shadow decisions (and their count) only with ``include_shadow``."""
    run = _one(conn, Run, "SELECT r.*, (SELECT COUNT(*) FROM decisions d WHERE d.run_id = r.id AND (? OR d.shadow = 0)) "
                          "AS n_decisions FROM runs r WHERE r.id = ?", (int(include_shadow), run_id))
    if run is None:
        return None
    args = (run_id,)
    return RunDetail(
        run=run,
        decisions=_all(conn, Decision, "SELECT * FROM decisions WHERE run_id = ? AND (? OR shadow = 0) ORDER BY id",
                       (run_id, int(include_shadow))),
        role_calls=_all(conn, RoleCall, "SELECT * FROM role_calls WHERE run_id = ? ORDER BY id", args),
        x_payloads=_all(conn, XPayload, "SELECT * FROM x_payloads WHERE run_id = ? ORDER BY id", args),
        retail_payloads=_all(conn, RetailPayload, "SELECT * FROM retail_payloads WHERE run_id = ? ORDER BY id", args),
        scans=_all(conn, Scan, "SELECT * FROM scans WHERE run_id = ? ORDER BY id", args),
        jobs=_all(conn, Job, "SELECT * FROM jobs WHERE run_id = ? ORDER BY id", args),
        digests=_all(conn, Digest, "SELECT * FROM digests WHERE run_id = ? ORDER BY id", args),
    )


def ticker_history(conn: sqlite3.Connection, ticker: str, limit: int | None = None, *,
                   include_shadow: bool = False) -> list[Decision]:
    """A ticker's main decisions (shadow only on request), newest first, each with its settlements attached."""
    decisions = _all(conn, Decision,
                     "SELECT * FROM decisions WHERE ticker = ? COLLATE NOCASE AND (? OR shadow = 0) "
                     "ORDER BY decided_at DESC, id DESC LIMIT ?",
                     (ticker, int(include_shadow), -1 if limit is None else limit))
    out = []
    for decision in decisions:
        settled = _all(conn, Settlement, "SELECT * FROM settlements WHERE decision_id = ? ORDER BY horizon_days",
                       (decision.id,))
        out.append(Decision(**{**decision.__dict__, "settlements": tuple(settled)}))
    return out


def latest_decision_per_ticker(conn: sqlite3.Connection, *, include_shadow: bool = False) -> list[Decision]:
    """The newest decision of each ticker (shadow runs excluded unless asked), ordered by ticker."""
    return _all(
        conn, Decision,
        "SELECT d.* FROM decisions d WHERE (? OR d.shadow = 0) AND d.id = ("
        "SELECT d2.id FROM decisions d2 WHERE d2.ticker = d.ticker AND (? OR d2.shadow = 0) "
        "ORDER BY d2.decided_at DESC, d2.id DESC LIMIT 1) ORDER BY d.ticker",
        (int(include_shadow), int(include_shadow)),
    )


def latest_scan(conn: sqlite3.Connection) -> Scan | None:
    return _one(conn, Scan, "SELECT * FROM scans ORDER BY created_at DESC, id DESC LIMIT 1")


def latest_health(conn: sqlite3.Connection) -> HealthSnapshot | None:
    return _one(conn, HealthSnapshot, "SELECT * FROM health_snapshots ORDER BY taken_at DESC, id DESC LIMIT 1")


def latest_digest(conn: sqlite3.Connection) -> Digest | None:
    return _one(conn, Digest, "SELECT * FROM digests ORDER BY day DESC, id DESC LIMIT 1")


def usage_by_day_provider(conn: sqlite3.Connection, days: int = 7, *, now: datetime | None = None) -> list[UsageDay]:
    """role_calls summed per (start day of the run, provider, model) for the last ``days`` days, oldest first."""
    now = now or datetime.now(UTC)
    since = (now - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")
    return _all(
        conn, UsageDay,
        "SELECT substr(r.started_at, 1, 10) AS day, c.provider AS provider, c.model AS model, "
        "SUM(c.calls) AS calls, SUM(c.failures) AS failures, SUM(c.input_tokens) AS input_tokens, "
        "SUM(c.output_tokens) AS output_tokens, SUM(c.wall_ms) AS wall_ms "
        "FROM role_calls c JOIN runs r ON r.id = c.run_id WHERE r.started_at >= ? "
        "GROUP BY day, c.provider, c.model ORDER BY day, c.provider, c.model",
        (since,),
    )


def unsettled_decisions(conn: sqlite3.Connection, horizon_days: int, *, as_of: date | str | None = None,
                        include_shadow: bool = True) -> list[Decision]:
    """Decisions with no settlement at this horizon whose horizon has elapsed (trade_date + N days <= as_of)."""
    as_of = str(as_of) if as_of else date.today().isoformat()
    return _all(
        conn, Decision,
        "SELECT d.* FROM decisions d WHERE (? OR d.shadow = 0) AND date(d.trade_date, ?) <= date(?) "
        "AND NOT EXISTS (SELECT 1 FROM settlements s WHERE s.decision_id = d.id AND s.horizon_days = ?) "
        "ORDER BY d.trade_date, d.id",
        (int(include_shadow), f"+{int(horizon_days)} days", as_of, int(horizon_days)),
    )
