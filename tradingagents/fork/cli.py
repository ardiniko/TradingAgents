"""Fork CLI commands, registered on the main Typer app by ``register(app)``."""

import json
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


def register(app: typer.Typer) -> None:
    app.command()(doctor)
    app.command()(scan)
