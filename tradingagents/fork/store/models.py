"""Typed rows returned by the store API.

JSON columns are decoded to Python values. Text fields (thesis, reasons, notes) come back
exactly as stored: they may hold untrusted text, so the renderer must escape them
(Jinja autoescape / ``html.escape``; MISTAKES #16).
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field, fields
from typing import Any, ClassVar, Self

RUN_KINDS = ("analysis", "scan", "daily", "settle")
RUN_STATUSES = ("running", "ok", "degraded", "failed", "cancelled")
RUN_TRIGGERS = ("cli", "timer", "dashboard", "scan")
JOB_STATUSES = ("queued", "running", "done", "failed", "cancelled")
JOB_TERMINAL = ("done", "failed", "cancelled")


class _Row:
    JSON: ClassVar[tuple[str, ...]] = ()
    BOOL: ClassVar[tuple[str, ...]] = ()

    @classmethod
    def from_row(cls, row: sqlite3.Row | dict) -> Self:
        data = dict(row)
        kwargs: dict[str, Any] = {}
        for item in fields(cls):
            if item.name not in data:
                continue
            value = data[item.name]
            if item.name in cls.JSON and isinstance(value, str):
                value = json.loads(value)
            elif item.name in cls.BOOL and value is not None:
                value = bool(value)
            kwargs[item.name] = value
        return cls(**kwargs)


@dataclass(frozen=True)
class Run(_Row):
    JSON: ClassVar[tuple[str, ...]] = ("notes",)
    id: int
    kind: str
    started_at: str
    status: str
    trigger: str
    finished_at: str | None = None
    fork_version: str | None = None
    upstream_version: str | None = None
    error_category: str | None = None
    notes: dict | None = None
    n_decisions: int = 0   # filled by recent_runs()


@dataclass(frozen=True)
class Decision(_Row):
    JSON: ClassVar[tuple[str, ...]] = ("degraded_flags", "role_map")
    BOOL: ClassVar[tuple[str, ...]] = ("shadow",)
    id: int
    run_id: int
    ticker: str
    trade_date: str
    decided_at: str
    rating: str
    asset_class: str | None = None
    thesis: str | None = None
    report_path: str | None = None
    inputs_hash: str | None = None
    degraded_flags: list = field(default_factory=list)
    shadow: bool = False
    role_map: dict | None = None
    settlements: tuple[Settlement, ...] = ()   # filled by ticker_history()


@dataclass(frozen=True)
class RoleCall(_Row):
    id: int
    run_id: int
    role: str
    decision_id: int | None = None
    ticker: str | None = None
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    calls: int = 0
    failures: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    wall_ms: int = 0
    fallback_from: str | None = None


@dataclass(frozen=True)
class XPayload(_Row):
    JSON: ClassVar[tuple[str, ...]] = ("payload", "usage")
    id: int
    ticker: str
    fetched_at: str
    status: str
    run_id: int | None = None
    trade_date: str | None = None
    reason: str | None = None
    cashtag: str | None = None
    payload: dict | None = None
    usage: dict | None = None


@dataclass(frozen=True)
class RetailPayload(_Row):
    JSON: ClassVar[tuple[str, ...]] = ("payload",)
    id: int
    ticker: str
    fetched_at: str
    payload: dict
    run_id: int | None = None
    trade_date: str | None = None


@dataclass(frozen=True)
class Scan(_Row):
    JSON: ClassVar[tuple[str, ...]] = ("degraded_reasons", "sources", "items", "usage")
    BOOL: ClassVar[tuple[str, ...]] = ("degraded",)
    id: int
    created_at: str
    run_id: int | None = None
    top_n: int | None = None
    degraded: bool = False
    degraded_reasons: dict = field(default_factory=dict)
    sources: dict = field(default_factory=dict)
    items: list = field(default_factory=list)
    usage: dict | None = None
    md_path: str | None = None
    json_path: str | None = None


@dataclass(frozen=True)
class HealthSnapshot(_Row):
    JSON: ClassVar[tuple[str, ...]] = ("payload",)
    BOOL: ClassVar[tuple[str, ...]] = ("ok",)
    id: int
    taken_at: str
    ok: bool
    payload: dict


@dataclass(frozen=True)
class Settlement(_Row):
    BOOL: ClassVar[tuple[str, ...]] = ("hit",)
    id: int
    decision_id: int
    horizon_days: int
    settled_at: str
    close_at_decision: float | None = None
    close_at_horizon: float | None = None
    ret: float | None = None
    bench_ticker: str | None = None
    bench_ret: float | None = None
    excess: float | None = None
    hit: bool | None = None


@dataclass(frozen=True)
class Job(_Row):
    JSON: ClassVar[tuple[str, ...]] = ("params",)
    id: int
    kind: str
    status: str
    created_at: str
    params: dict = field(default_factory=dict)
    started_at: str | None = None
    finished_at: str | None = None
    run_id: int | None = None
    pid: int | None = None
    log_path: str | None = None
    error_category: str | None = None


@dataclass(frozen=True)
class Digest(_Row):
    id: int
    day: str
    created_at: str
    run_id: int | None = None
    md_path: str | None = None
    html_path: str | None = None


@dataclass(frozen=True)
class UsageDay(_Row):
    """One (day, provider, model) bucket of role_calls, by the owning run's start day."""

    day: str
    provider: str | None
    model: str | None
    calls: int
    failures: int
    input_tokens: int
    output_tokens: int
    wall_ms: int


@dataclass(frozen=True)
class RunDetail:
    run: Run
    decisions: list[Decision]
    role_calls: list[RoleCall]
    x_payloads: list[XPayload]
    retail_payloads: list[RetailPayload]
    scans: list[Scan]
    jobs: list[Job]
    digests: list[Digest]
