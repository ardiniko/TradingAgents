"""Record every fork analysis into the decision DB (T3.2).

``record_analysis`` is called from ``TradingAgentsGraph.record_decision``, so the propagate
path, the CLI stream path and everything built on them (scan ``--analyze-top``, daily,
dashboard jobs) record the same way. With the fork off it returns before touching the store.

One analysis writes: a ``runs`` row (kind ``analysis``, unless ``TRADINGAGENTS_RUN_ID``
attaches it to a parent run that a daily or dashboard job created), one ``decisions`` row,
the run's ``role_calls`` (same data as ``fork_usage.json``), and the X and retail payloads the
sentiment node used (``collect.last_context``).

A recorder failure never fails the analysis. It is logged with a fixed category only, never
the exception text (MISTAKES #19), and a run row it created is closed ``failed``/``degraded``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

RUN_ID_ENV = "TRADINGAGENTS_RUN_ID"
TRIGGER_ENV = "TRADINGAGENTS_RUN_TRIGGER"
DEFAULT_TRIGGER = "cli"
THESIS_MAX = 280
REPORT_KEYS = ("market_report", "sentiment_report", "news_report", "fundamentals_report")

_SUMMARY_RE = re.compile(r"^\W*executive\s+summary\W*[:\-]\s*(?P<text>.+)$", re.I)
_LABEL_RE = re.compile(r"^\W*(rating|price\s+target|time\s+horizon|investment\s+thesis)\b", re.I)
_REASON_RE = re.compile(r"^[a-z0-9_]{1,40}$")


def _fork_version() -> str | None:
    try:
        return (Path(__file__).resolve().parents[2] / "FORK_VERSION").read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _category(exc: BaseException) -> str:
    if isinstance(exc, sqlite3.Error):
        return "db_error"
    if isinstance(exc, OSError):
        return "io_error"
    return "recorder_error"


def _plain(value: Any) -> Any:
    return value.model_dump(mode="json") if hasattr(value, "model_dump") else value


def _digest(value: Any) -> str | None:
    value = _plain(value)
    if value is None:
        return None
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def inputs_hash(ticker: str, trade_date: str, reports: Mapping[str, Any], x_payload: Any = None,
                retail_payload: Any = None) -> str:
    """sha256 of the canonical JSON of the prefetched inputs (deterministic, key-order independent)."""
    canonical = {
        "ticker": str(ticker),
        "trade_date": str(trade_date),
        "reports": {key: str(reports.get(key) or "") for key in REPORT_KEYS},
        "x": _digest(x_payload),
        "retail": _digest(retail_payload),
    }
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def thesis_from(decision: str | None) -> str | None:
    """One line from the PM decision: its ``Executive Summary`` value, else the first prose line.

    Skips blank lines, headings, and the Rating / Price Target / Time Horizon / Investment
    Thesis label lines; strips markdown emphasis; capped at ``THESIS_MAX`` characters.
    """
    first = None
    for raw in str(decision or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        match = _SUMMARY_RE.match(line)
        if match:
            first = match.group("text")
            break
        if first is None and not line.startswith("#") and not _LABEL_RE.match(line):
            first = line
    if first is None:
        return None
    text = " ".join(re.sub(r"[*_`]+", "", first).split())
    if not text:
        return None
    return text if len(text) <= THESIS_MAX else text[: THESIS_MAX - 1] + "…"


def _trigger(environ: Mapping[str, str]) -> str:
    from .store.models import RUN_TRIGGERS

    value = str(environ.get(TRIGGER_ENV, "")).strip().lower()
    return value if value in RUN_TRIGGERS else DEFAULT_TRIGGER


def _role_map(config: Mapping, environ: Mapping[str, str]) -> tuple[dict, dict]:
    """(describe-able role map for the decision row, role -> effort)."""
    from .config import load_fork_config

    loaded = load_fork_config(config, environ)
    if loaded is None:
        return {}, {}

    def describe(spec) -> dict:
        return {"provider": spec.provider, "model": spec.model, "effort": spec.effort,
                "fallback": [describe(f) for f in spec.fallback]}

    return ({role: describe(spec) for role, spec in sorted(loaded.roles.items())},
            {role: spec.effort for role, spec in loaded.roles.items() if spec.effort})


def _asset_class(ticker: str) -> str | None:
    try:
        from . import asset_class

        return asset_class.classify(ticker)
    except Exception:  # noqa: BLE001 - classification never blocks recording
        return None


def _report_dir(config: Mapping, ticker: str, trade_date: str) -> str | None:
    """The run's output directory under results_dir (state log, fork_usage.json), if it exists."""
    try:
        from tradingagents.dataflows.symbols import safe_ticker_component

        path = Path(str(config.get("results_dir"))) / safe_ticker_component(ticker) / str(trade_date)
        return str(path) if path.is_dir() else None
    except Exception:  # noqa: BLE001
        return None


def _usage(role_cache: dict | None, ticker: str, trade_date: str) -> dict | None:
    from .usage import USAGE_KEY

    recorder = role_cache.get(USAGE_KEY) if role_cache else None
    if recorder is None:
        return None
    data = recorder.snapshot(ticker=ticker, trade_date=str(trade_date))
    return data if data["roles"] else None


def started_now() -> str | None:
    """The store's "now", for the graph to stamp an analysis start; None if the store is unavailable."""
    try:
        from .store import now_iso

        return now_iso()
    except Exception:  # noqa: BLE001 - never break an analysis for a timestamp
        return None


def _valid_start(value: Any) -> str | None:
    """``value`` when it is a store-format timestamp, else None (the run then starts "now")."""
    from datetime import datetime

    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%S")
    except (TypeError, ValueError):
        return None
    return value


def _attach_or_start(conn, store, environ: Mapping[str, str], config: Mapping,
                     started_at: str | None = None) -> tuple[int, bool]:
    """(run id, created here). ``TRADINGAGENTS_RUN_ID`` attaches to an existing run.

    ``started_at`` applies only to a run created here; an attached run keeps its own start."""
    raw = str(environ.get(RUN_ID_ENV, "")).strip()
    if raw.isdigit() and conn.execute("SELECT 1 FROM runs WHERE id = ?", (int(raw),)).fetchone():
        return int(raw), False
    from tradingagents import __version__

    run_id = store.start_run(conn, "analysis", _trigger(environ), fork_version=_fork_version(),
                             upstream_version=__version__, started_at=_valid_start(started_at))
    return run_id, True


def record_analysis(config: Mapping, ticker: str, trade_date: Any, final_state: Mapping,
                    role_cache: dict | None = None, *, environ: Mapping[str, str] | None = None,
                    started_at: str | None = None) -> int | None:
    """Write one finished analysis to the decision DB; returns the decision id, else None.

    ``started_at`` (store timestamp format) is when the analysis began; it dates a standalone run only.

    No-op (and no DB access) with the fork off or without a final decision. Never raises.
    """
    from .sentiment import collect

    environ = os.environ if environ is None else environ
    if not collect.fork_on(config, environ) or not final_state.get("final_trade_decision"):
        return None
    conn = run_id = None
    created = False
    decision_id = None
    try:
        from tradingagents.agents.rating import run_rating

        from . import shadow, store

        ticker, trade_date = str(ticker), str(trade_date)
        decision = str(final_state["final_trade_decision"])
        flags = [str(f) for f in final_state.get("degraded") or []]
        context = collect.last_context(ticker, trade_date, consume=True)
        x_payload = _plain(getattr(context, "x", None))
        retail_payload = _plain(getattr(context, "retail", None))
        role_map, efforts = _role_map(config, environ)
        usage = _usage(role_cache, ticker, trade_date)

        conn = store.connect()
        run_id, created = _attach_or_start(conn, store, environ, config, started_at)
        decision_id = store.add_decision(
            conn, run_id=run_id, ticker=ticker, trade_date=trade_date, rating=run_rating(dict(final_state)),
            thesis=thesis_from(decision), asset_class=_asset_class(ticker),
            report_path=_report_dir(config, ticker, trade_date),
            inputs_hash=inputs_hash(ticker, trade_date, final_state, x_payload, retail_payload),
            degraded_flags=flags, role_map=role_map or None)
        if usage:
            store.add_role_calls(conn, run_id, usage, decision_id=decision_id, ticker=ticker, efforts=efforts)
        if context is not None:
            reason = getattr(context.x, "reason", None)
            store.add_x_payload(
                conn, run_id=run_id, ticker=ticker, trade_date=trade_date, status=context.x_status,
                reason=reason if isinstance(reason, str) and _REASON_RE.match(reason) else None,
                cashtag=getattr(context.x, "cashtag", None), payload=x_payload,
                usage=(x_payload or {}).get("usage") or None)
            if retail_payload is not None:
                store.add_retail_payload(conn, run_id=run_id, ticker=ticker, trade_date=trade_date,
                                         payload=retail_payload)
        if created:
            store.finish_run(conn, run_id, "degraded" if flags else "ok")
        # T5.3 shadow PM on an alternate provider. Runs LAST (T5.7): a slow, hung or killed shadow call can
        # never leave the run "running" or cost payloads. Its failures stay its own.
        try:
            shadow.record_shadow(
                conn, store, config=config, environ=environ, run_id=run_id, ticker=ticker,
                trade_date=trade_date, final_state=final_state,
                inputs_hash=inputs_hash(ticker, trade_date, final_state, x_payload, retail_payload),
                asset_class=_asset_class(ticker), report_path=_report_dir(config, ticker, trade_date),
                degraded_flags=flags)
        except Exception as exc:  # noqa: BLE001 - the main decision is already recorded
            logger.warning("fork shadow failed (%s)", _category(exc))
        return decision_id
    except Exception as exc:  # noqa: BLE001 - recording must never fail the analysis
        category = _category(exc)
        logger.warning("fork recorder failed (%s)", category)
        if conn is not None and created and run_id is not None:
            try:
                from . import store

                store.finish_run(conn, run_id, "degraded" if decision_id else "failed", error_category=category)
            except Exception:  # noqa: BLE001
                pass
        return decision_id
    finally:
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()
