"""Fork CLI commands, registered on the main Typer app by ``register(app)``."""

import json
from enum import StrEnum
from typing import Annotated

import typer


def doctor(
    live: Annotated[bool, typer.Option("--live", help="Make one cheap call per provider")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable output")] = False,
):
    """Check each subscription: CLI path and version, login state, estimated Grok expiry."""
    from tradingagents.fork import doctor as checks

    report = checks.collect(live=live)
    typer.echo(json.dumps(report, indent=2) if as_json else checks.render(report))
    raise typer.Exit(code=0 if report["ok"] else 1)


def scan(
    top: Annotated[int, typer.Option("--top", min=1, help="Rows to keep")] = 15,
    analyze_top: Annotated[
        int, typer.Option("--analyze-top", min=0,
                          help="Run full analyses, one after another, for the top K symbols not on the watchlist")
    ] = 0,
    as_json: Annotated[bool, typer.Option("--json", help="Print the scan as JSON")] = False,
    no_x: Annotated[bool, typer.Option("--no-x", help="Skip the Grok X buzz call")] = False,
):
    """Scan Reddit (ApeWisdom) and X for what is trending; write JSON + markdown under scans/."""
    from tradingagents.fork import scan as scanner
    from tradingagents.fork.lock import AlreadyRunning, run_lock

    try:
        with run_lock():  # held for the scan and every analysis
            result = scanner.run_scan(top=top, use_x=not no_x)
            json_path, md_path = scanner.write_scan(result)
            if analyze_top:
                result["analyses"] = scanner.analyze_top(result, analyze_top)
                scanner.write_scan(result)
    except AlreadyRunning as exc:
        typer.echo(f"already running: {exc}", err=True)
        raise typer.Exit(code=3) from None
    if as_json:
        typer.echo(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        typer.echo(md_path.read_text(encoding="utf-8"))
        typer.echo(f"Wrote {json_path} and {md_path}")
    raise typer.Exit(code=0 if result["rows"] else 1)


class Profile(StrEnum):
    lean = "lean"
    full = "full"


class Trigger(StrEnum):
    timer = "timer"
    cli = "cli"


def daily(
    force: Annotated[bool, typer.Option("--force", help="Run on weekends and NYSE holidays too")] = False,
    profile: Annotated[Profile, typer.Option("--profile", help="lean (default) or full depth")] = Profile.lean,
    no_scan: Annotated[bool, typer.Option("--no-scan", help="Skip the trending scan")] = False,
    analyze_top: Annotated[
        int, typer.Option("--analyze-top", min=0, help="Also analyse the top K scan symbols not on the watchlist")
    ] = 0,
    trigger: Annotated[Trigger, typer.Option("--trigger", help="Who started it (the systemd unit passes timer)")]
    = Trigger.cli,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Print the plan and run nothing")] = False,
    deadline_min: Annotated[
        float, typer.Option("--deadline-min", min=1, help="Stop starting tickers after this many minutes (digest still written)")
    ] = 210,
):
    """Run the watchlist: health check, scan, one analysis per ticker, then a digest."""
    from tradingagents.fork import daily as runner

    code = runner.run(runner.Options(force=force, profile=profile.value, no_scan=no_scan,
                                     analyze_top=analyze_top, trigger=trigger.value, dry_run=dry_run,
                                     deadline_min=deadline_min))
    raise typer.Exit(code=code)


def settle(
    as_of: Annotated[str | None, typer.Option("--as-of", help="Score as of this date, YYYY-MM-DD (default: today, NY)")]
    = None,
    horizons: Annotated[str, typer.Option("--horizons", help="Trading-day horizons, comma separated")] = "1,5,20",
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Compute and print, write nothing")] = False,
):
    """Score past decisions against forward returns vs their benchmark (append-only, idempotent)."""
    from datetime import date

    from tradingagents.fork import scoring, store

    try:
        day = date.fromisoformat(as_of) if as_of else None
        hs = tuple(int(h) for h in horizons.split(",") if h.strip())
        if not hs or any(h <= 0 for h in hs):
            raise ValueError("horizons")
    except ValueError:
        typer.echo("invalid --as-of (YYYY-MM-DD) or --horizons (positive integers, comma separated)", err=True)
        raise typer.Exit(code=2) from None
    conn = store.connect()
    try:
        typer.echo(scoring.settle(conn, as_of=day, horizons=hs, dry_run=dry_run).render())
    except scoring.FutureAsOfError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from None
    finally:
        conn.close()


def register(app: typer.Typer) -> None:
    from tradingagents.fork.dashboard import cli as dashboard_cli

    app.command()(doctor)
    app.command()(scan)
    app.command()(daily)
    app.command()(settle)
    dashboard_cli.register(app)
