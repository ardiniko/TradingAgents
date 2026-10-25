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


def register(app: typer.Typer) -> None:
    app.command()(doctor)
