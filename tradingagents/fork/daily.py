"""``tradingagents daily``: the unattended watchlist run (T3.5, SPEC flow 5).

Order of work, under the global run lock:
  1. ``health.snapshot()`` (taken BEFORE the lock, so the dashboard's lock flag is honest);
  2. take the run lock (another holder: exit 3, "already running");
  3. a parent ``runs`` row, kind ``daily``;
  4. the scan, stored through ``store.add_scan`` (``--no-scan`` skips it);
  5. each watchlist ticker in sequence as a CLI child process with every option explicit
     (MISTAKES #20), stdin closed, the profile + run env, a timeout, and its own log file;
  6. the digest, then the parent run closes ``ok`` / ``degraded`` / ``failed``.

One ticker failing never stops the rest. Weekends and NYSE holidays exit 0 ("market closed")
unless ``--force``. Child logs are kept on disk only; nothing from them reaches the DB, the
digest or the notes (MISTAKES #19): outcomes are fixed status tokens.
"""

from __future__ import annotations

import contextlib
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import typer

from tradingagents.fork import digest, health, profiles, scan, store, watchlist
from tradingagents.fork.lock import AlreadyRunning, run_lock
from tradingagents.fork.paths import fork_home

logger = logging.getLogger(__name__)

NY = ZoneInfo("America/New_York")
CALENDAR = "XNYS"
TICKER_TIMEOUT = 30 * 60
SCAN_TOP = 15
TRIGGERS = ("timer", "cli")


@dataclass(frozen=True)
class Options:
    force: bool = False
    profile: str = profiles.DEFAULT_PROFILE
    no_scan: bool = False
    analyze_top: int = 0
    trigger: str = "cli"
    dry_run: bool = False
    timeout: int = TICKER_TIMEOUT


@dataclass(frozen=True)
class Market:
    session_date: date      # the trade date: today when open, else the latest session before today
    is_session: bool
    reason: str | None = None   # "weekend" | "holiday" when closed


# --- market calendar -----------------------------------------------------------------------

def market_status(now: datetime | None = None) -> Market:
    """Is the NYSE open on the current America/New_York date, and which date do we trade?"""
    today = (now or datetime.now(NY)).astimezone(NY).date()
    try:
        import exchange_calendars as xcals
        import pandas as pd

        calendar = xcals.get_calendar(CALENDAR)
        stamp = pd.Timestamp(today)
        if calendar.is_session(stamp):
            return Market(today, True)
        session = calendar.date_to_session(stamp, direction="previous").date()
        return Market(session, False, "weekend" if today.weekday() >= 5 else "holiday")
    except Exception:   # noqa: BLE001 - calendar bounds / import trouble: fall back to weekdays
        logger.warning("exchange calendar unavailable, using weekdays only")
        if today.weekday() < 5:
            return Market(today, True)
        back = today.weekday() - 4
        return Market(date.fromordinal(today.toordinal() - back), False, "weekend")


# --- plan ----------------------------------------------------------------------------------

@dataclass(frozen=True)
class Plan:
    day: str
    market: Market
    tickers: list[tuple[str, str]]   # (symbol, analysts)
    profile: str
    env_keys: list[str]
    warnings: list[str]


def build_plan(opts: Options, market: Market, wl: watchlist.Watchlist) -> Plan:
    return Plan(
        day=market.session_date.isoformat(), market=market,
        tickers=[(s, scan.analysts_for(s)) for s in wl.symbols], profile=opts.profile,
        env_keys=profiles.env_keys(opts.profile), warnings=list(wl.warnings),
    )


def render_plan(plan: Plan, opts: Options, wl: watchlist.Watchlist) -> str:
    lines = ["daily plan (dry run, nothing is executed)",
             f"  trade date: {plan.day}",
             "  market: " + ("open" if plan.market.is_session else
                             f"closed ({plan.market.reason}); a real run exits 0 unless --force"),
             f"  profile: {plan.profile}",
             f"  trigger: {opts.trigger}",
             f"  scan: {'skipped (--no-scan)' if opts.no_scan else f'top {SCAN_TOP}'}",
             f"  analyze-top: {opts.analyze_top}" + (" (symbols chosen after the scan)" if opts.analyze_top else ""),
             f"  timeout per ticker: {opts.timeout}s",
             f"  watchlist: {wl.path} ({len(plan.tickers)} symbols)" + ("" if wl.exists else " [file missing]")]
    lines += [f"    {i}. {symbol}  --analysts {analysts}" for i, (symbol, analysts) in enumerate(plan.tickers, 1)]
    lines.append("  child env keys (values not shown): " + ", ".join(plan.env_keys))
    lines += [f"  warning: {w}" for w in plan.warnings]
    return "\n".join(lines)


# --- one child process ---------------------------------------------------------------------

def run_child(symbol: str, day: str, analysts: str, *, env: dict[str, str], log_path: Path,
              timeout: int = TICKER_TIMEOUT, grace: float = scan.KILL_GRACE) -> dict:
    """Run one analysis CLI child: stdin closed, output to ``log_path``, killed after ``timeout``.

    The child gets its own session so a timeout also stops what it spawned (``claude`` / ``grok``).
    Returns ``{"status": "ok" | "failed" | "timeout", "returncode", "wall_ms"}``.
    """
    started = time.monotonic()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    status, rc = "failed", None
    try:
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as log:
            status, rc = scan.run_group(scan.analysis_argv(symbol, day, analysts), env=env, timeout=timeout,
                                        stdout=log, grace=grace)
    except OSError:
        status, rc = "failed", None
    return {"status": status, "returncode": rc, "wall_ms": int((time.monotonic() - started) * 1000)}


# --- the run -------------------------------------------------------------------------------

def _grok_down(snap, scan_result: dict | None) -> bool:
    sub = (snap.subscriptions or {}).get("grok") if snap is not None else None
    if sub is not None and not sub.ok:
        return True
    return bool(scan_result and "grok_x" in (scan_result.get("degraded_reasons") or {}))


def _decision_for(conn, run_id: int, symbol: str):
    row = conn.execute(
        "SELECT * FROM decisions WHERE run_id = ? AND ticker = ? COLLATE NOCASE ORDER BY id DESC LIMIT 1",
        (run_id, symbol)).fetchone()
    return store.Decision.from_row(row) if row is not None else None


def _outcome(conn, run_id: int, symbol: str, source: str, child: dict) -> dict:
    """Combine the child's exit with what it recorded: a decision row is the proof it worked."""
    decision = _decision_for(conn, run_id, symbol)
    status = child["status"]
    reason = None
    if decision is None:
        if status == "ok":
            status, reason = "failed", "no_decision"
        else:
            reason = status
    elif status == "ok":
        status = "degraded" if decision.degraded_flags else "ok"
    elif status == "failed":
        status, reason = "degraded", "exit_nonzero"   # decided, then the process failed
    return {"symbol": symbol, "source": source, "status": status, "reason": reason,
            "returncode": child.get("returncode"), "wall_ms": child.get("wall_ms"),
            "decision_id": decision.id if decision else None}


def run_status(outcomes: list[dict], grok_down: bool, extra_degraded: bool = False) -> str:
    own = [o for o in outcomes if o["source"] == "watchlist"]
    if own and all(o["status"] in ("failed", "timeout") for o in own):
        return "failed"
    degraded = grok_down or extra_degraded or any(o["status"] != "ok" for o in outcomes)
    return "degraded" if degraded else "ok"


def _fork_versions() -> tuple[str | None, str]:
    from tradingagents import __version__
    from tradingagents.fork import recorder

    return recorder._fork_version(), __version__


def _run_settle(conn) -> bool:
    """Forward-score past decisions first (T5.1). A failure only degrades the run; True = ok."""
    try:
        from tradingagents.fork import scoring

        typer.echo("settle: " + scoring.settle(conn).render().splitlines()[0])
        return True
    except Exception:   # noqa: BLE001 - settling never aborts the daily run
        logger.warning("daily: settle failed")
        typer.echo("settle: failed")
        return False


def _execute(opts: Options, plan: Plan, snap, wl: watchlist.Watchlist, runner: Callable[..., dict]) -> int:
    echo = typer.echo
    conn = store.connect()
    fork_version, upstream = _fork_versions()
    run_id = store.start_run(conn, "daily", opts.trigger, fork_version=fork_version, upstream_version=upstream)
    day = plan.day
    outcomes: list[dict] = []
    scan_result: dict | None = None
    scan_state = "skipped"
    final = "failed"
    notes: dict = {}
    try:
        settle_ok = _run_settle(conn)
        if not opts.no_scan:
            try:
                scan_result = scan.run_scan(top=SCAN_TOP)
                json_path, md_path = scan.write_scan(scan_result)
                store.add_scan(conn, scan_result, run_id=run_id, md_path=str(md_path), json_path=str(json_path))
                scan_state = "degraded" if scan_result.get("degraded") else "ok"
            except Exception:   # noqa: BLE001 - a failed scan degrades the run, never stops it
                logger.warning("daily: scan failed")
                scan_result, scan_state = None, "failed"
            echo(f"scan: {scan_state}")

        logs = fork_home() / "logs" / f"daily-{day}"

        def analyse(symbol: str, day_: str, analysts: str, source: str = "watchlist") -> dict:
            env = profiles.child_env(profile=opts.profile, run_id=run_id, trigger=opts.trigger)
            try:
                child = runner(symbol, day_, analysts, env=env, log_path=logs / f"{symbol}.log",
                               timeout=opts.timeout)
            except Exception:   # noqa: BLE001 - one ticker never stops the rest
                child = {"status": "failed", "returncode": None, "wall_ms": None}
            outcome = _outcome(conn, run_id, symbol, source, child)
            echo(f"{symbol}: {outcome['status']}")
            return outcome

        for symbol, analysts in plan.tickers:
            outcomes.append(analyse(symbol, day, analysts))

        if opts.analyze_top and scan_result is not None:
            extra = scan.analyze_top(
                {**scan_result, "date": day}, opts.analyze_top, watchlist=set(wl.symbols),
                runner=lambda s, d, a: analyse(s, d, a, "scan"))
            outcomes += [o for o in extra if o.get("status") != "skipped"]

        grok_down = _grok_down(snap, scan_result)
        final = run_status(outcomes, grok_down, scan_state == "failed" or not settle_ok)
        notes = {"date": day, "profile": opts.profile, "scan": scan_state, "grok_down": grok_down,
                 "settle": "ok" if settle_ok else "failed",
                 "tickers": [{k: o[k] for k in ("symbol", "source", "status", "returncode", "wall_ms")}
                             for o in outcomes]}
        try:
            data = digest.build(conn, day=day, run_id=run_id, status=final, profile=opts.profile,
                                outcomes=outcomes, scan=scan_result, health=snap,
                                scan_note="Scan skipped (--no-scan)." if opts.no_scan else "Scan failed.")
            md_path, html_path = digest.write_digest(conn, data, run_id=run_id)
            echo(f"digest: {md_path} and {html_path}")
        except Exception:   # noqa: BLE001 - the digest is a report, not the work
            logger.warning("daily: digest failed")
            notes["digest"] = "failed"
            final = "degraded" if final == "ok" else final
            echo("digest: failed")
        store.finish_run(conn, run_id, final, notes=notes,
                         error_category="all_failed" if final == "failed" else None)
    except KeyboardInterrupt:
        store.finish_run(conn, run_id, "cancelled", notes=notes)
        raise
    except Exception:
        with contextlib.suppress(Exception):
            store.finish_run(conn, run_id, "failed", notes=notes, error_category="daily_error")
        raise
    finally:
        with contextlib.suppress(Exception):
            conn.close()
    echo(f"daily {final} ({len(outcomes)} analyses)")
    return 1 if final == "failed" else 0


def run(opts: Options, *, now: datetime | None = None,
        runner: Callable[..., dict] | None = None) -> int:
    """The whole command; returns the process exit code (0 ok/degraded/closed, 1 failed, 3 locked)."""
    echo = typer.echo
    profiles.profile_env(opts.profile)   # unknown profile: ValueError before anything else
    market = market_status(now)
    wl = watchlist.load()
    plan = build_plan(opts, market, wl)
    if opts.dry_run:
        echo(render_plan(plan, opts, wl))
        return 0
    if not market.is_session and not opts.force:
        echo(f"market closed ({market.reason}); nothing to do (use --force to run anyway)")
        return 0
    for warning in wl.warnings:
        echo(f"warning: {warning}", err=True)
    if not wl.symbols:
        echo(f"watchlist is empty or missing ({wl.path}); nothing to do. "
             "See examples/watchlist.example.toml.")
        return 0
    snap = health.snapshot()   # before the lock, so the stored lock flag is not our own
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(run_lock())
        except AlreadyRunning as exc:
            echo(f"already running: {exc}", err=True)
            return 3
        return _execute(opts, plan, snap, wl, runner or run_child)
