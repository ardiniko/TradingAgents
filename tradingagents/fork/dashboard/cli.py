"""``tradingagents dashboard`` / ``python -m tradingagents.fork.dashboard``: serve on loopback only."""

from __future__ import annotations

import os
from typing import Annotated

import typer

from .app import ALLOWED_HOSTS, create_app

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765


def default_port() -> int:
    try:
        return int(os.environ.get("TRADINGAGENTS_DASHBOARD_PORT", ""))
    except ValueError:
        return DEFAULT_PORT


def is_loopback(host: str) -> bool:
    return host.strip().lower() in ALLOWED_HOSTS


def serve(host: str = DEFAULT_HOST, port: int | None = None) -> None:
    """Run uvicorn on ``host:port``; refuses (exit code 2) any non-loopback host."""
    if not is_loopback(host):
        typer.echo(f"Refusing to bind {host!r}: the dashboard has no login, so it only serves on "
                   "127.0.0.1 or localhost.", err=True)
        raise typer.Exit(code=2)
    import uvicorn

    uvicorn.run(create_app(), host=host, port=port or default_port(), log_level="info")


def dashboard(
    port: Annotated[int, typer.Option("--port", min=1, max=65535, help="Port to serve on")] = DEFAULT_PORT,
    host: Annotated[str, typer.Option("--host", help="Loopback address only")] = DEFAULT_HOST,
) -> None:
    """Serve the local dashboard (read-only views over the decision log)."""
    serve(host, port)


def register(app: typer.Typer) -> None:
    """Add the ``dashboard`` command to the fork's Typer app."""
    app.command("dashboard")(dashboard)
