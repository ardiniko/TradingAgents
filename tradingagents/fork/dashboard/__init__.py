"""Local dashboard (FastAPI + Jinja2 + HTMX): loopback only, read views over the decision log."""

from .app import create_app

__all__ = ["create_app"]
