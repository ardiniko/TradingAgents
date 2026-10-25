"""Dashboard app factory: read-only views over the decision log.

Security posture (ARCHITECTURE "Security model"): loopback only, a Host-header allowlist, strict
security headers on every response, Jinja2 autoescape ON for all templates and no inline script or
style anywhere (the CSP forbids both). DB text is untrusted: it only reaches HTML through autoescape.

Extending (T4.2 and later): drop a module into ``dashboard/routes/`` that exposes ``router``
(a ``fastapi.APIRouter``); ``create_app`` includes it automatically. Routes use ``get_conn`` for a
per-request store connection and ``render`` for templates; the shared paths live on ``app.state``
(``db_path``, ``fork_home``, ``results_dir``). A route that must loosen a header (the report viewer's
own CSP) sets it on its response: the middleware only fills headers a route left unset.
"""

from __future__ import annotations

import contextlib
import importlib
import pkgutil
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any

import jinja2
from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from tradingagents.fork import health as health_mod, scan as scan_mod, store
from tradingagents.fork.paths import fork_home as default_fork_home

HERE = Path(__file__).resolve().parent
TEMPLATES_DIR = HERE / "templates"
STATIC_DIR = HERE / "static"

ALLOWED_HOSTS = frozenset({"127.0.0.1", "localhost"})
CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
       "frame-ancestors 'none'")
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}

NAV = (
    ("home", "Overview", "/"),
    ("runs", "Runs", "/runs"),
    ("reports", "Reports", "/reports"),
    ("scans", "Scans", "/scans"),
    ("usage", "Usage", "/usage"),
    ("jobs", "Jobs", "/jobs"),
    ("health", "Health", "/health"),
    ("accuracy", "Accuracy", "/accuracy"),
)

POSITIVE = {"buy", "overweight"}
NEGATIVE = {"sell", "underweight"}
STATUS_TONE = {"ok": "pos", "done": "pos", "degraded": "warn", "failed": "neg", "running": "info",
               "queued": "info", "cancelled": "mute"}
SUBSCRIPTIONS = ("chatgpt", "claude", "grok")
_HOST_RE = re.compile(r"^(?P<host>\[[^\]]+\]|[^:]+)(?::(?P<port>\d{1,5}))?$")


# --- formatting helpers (also registered as Jinja filters) -------------------------------------

def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def human_delta(delta: timedelta) -> str:
    seconds = int(abs(delta.total_seconds()))
    if seconds < 90:
        return f"{seconds}s"
    if seconds < 5400:
        return f"{round(seconds / 60)}m"
    if seconds < 48 * 3600:
        return f"{round(seconds / 3600)}h"
    return f"{seconds // 86400}d"


def age(value: str | None, now: datetime | None = None) -> str:
    """'3h ago' for an ISO timestamp; an em dash when missing or unparseable."""
    then = parse_time(value)
    if then is None:
        return "—"
    delta = (now or datetime.now(UTC)) - then
    return "just now" if abs(delta.total_seconds()) < 45 else f"{human_delta(delta)} ago"


def duration(start: str | None, end: str | None) -> str:
    a, b = parse_time(start), parse_time(end)
    if a is None or b is None:
        return "—"
    return human_delta(b - a) if (b - a).total_seconds() >= 90 else f"{int((b - a).total_seconds())}s"


def stamp(value: str | None) -> str:
    """'2026-10-25 07:14' (UTC) for an ISO timestamp."""
    then = parse_time(value)
    return then.strftime("%Y-%m-%d %H:%M") if then else "—"


def rating_tone(rating: str | None) -> str:
    key = (rating or "").strip().lower()
    if key in POSITIVE:
        return "pos"
    if key in NEGATIVE:
        return "neg"
    if key == "hold":
        return "warn"
    return "mute"


def sparkpoints(values: Any, width: int = 96, height: int = 24, pad: int = 2) -> str:
    """SVG polyline ``points`` for a numeric series; '' when fewer than two finite values."""
    nums: list[float] = []
    for item in values or ():
        with contextlib.suppress(TypeError, ValueError):
            number = float(item)
            if number == number and abs(number) != float("inf"):
                nums.append(number)
    if len(nums) < 2:
        return ""
    low, high = min(nums), max(nums)
    span = (high - low) or 1.0
    step = (width - 2 * pad) / (len(nums) - 1)
    return " ".join(f"{pad + i * step:.1f},{height - pad - (v - low) / span * (height - 2 * pad):.1f}"
                    for i, v in enumerate(nums))


def clip(text: str | None, limit: int = 180) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


# --- shared dependencies for routes -------------------------------------------------------------

def get_conn(request: Request) -> Iterator[Any]:
    """Per-request store connection (migrated, WAL, row factory); closed afterwards."""
    conn = store.connect(request.app.state.db_path)
    try:
        yield conn
    finally:
        conn.close()


Conn = Annotated[Any, Depends(get_conn)]   # route parameter: ``conn: Conn``


def render(request: Request, name: str, status_code: int = 200, **context: Any) -> HTMLResponse:
    """Render ``name`` with the layout globals every page needs."""
    now = request.app.state.now()
    context.setdefault("active", "")
    context.setdefault("page_title", "")
    html = request.app.state.templates.get_template(name).render(
        request=request, nav=NAV, now=now, **context)
    return HTMLResponse(html, status_code=status_code)


def make_environment() -> jinja2.Environment:
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(TEMPLATES_DIR), autoescape=True,
                             undefined=jinja2.StrictUndefined, trim_blocks=True, lstrip_blocks=True)
    env.filters.update(age=age, stamp=stamp, rating_tone=rating_tone, sparkpoints=sparkpoints,
                       clip=clip, duration=duration)
    return env


# --- home view model ---------------------------------------------------------------------------

def _health_view(conn: Any, now: datetime) -> dict[str, Any]:
    try:
        snap = health_mod.latest(conn)
    except Exception:   # a corrupt snapshot must not take the page down
        snap = None
    view: dict[str, Any] = {"present": snap is not None, "pills": [], "stale": None, "notes": []}
    if snap is None:
        view["stale"] = "No health snapshot yet. Run `tradingagents doctor` or the daily run to record one."
        view["pills"] = [{"name": n, "tone": "mute", "state": "unknown", "version": None, "detail": None}
                         for n in SUBSCRIPTIONS]
        view.update(grok_expiry=None, last_daily=None, lock="unknown", overall=None)
        return view
    for name in SUBSCRIPTIONS:
        sub = snap.subscriptions.get(name)
        if sub is None:
            view["pills"].append({"name": name, "tone": "mute", "state": "unknown", "version": None,
                                  "detail": None})
            continue
        if sub.ok:
            tone, state = "pos", "ok"
        else:
            tone, state = "neg", "logged out" if not sub.logged_in else "problem"
        view["pills"].append({"name": name, "tone": tone, "state": state, "version": sub.version,
                              "detail": (sub.error_category or "").replace("_", " ") or None})
    grok = snap.subscriptions.get("grok")
    expiry = None
    expires = parse_time(grok.expires_at) if grok else None
    if expires is not None:
        left = expires - now
        if left.total_seconds() <= 0:
            expiry = {"tone": "neg", "text": "Grok login expired", "soon": True}
        else:
            soon = left <= health_mod.GROK_EXPIRY_SOON
            expiry = {"tone": "warn" if soon else "mute", "soon": soon,
                      "text": f"Grok login expires in {human_delta(left)}"}
    view["grok_expiry"] = expiry
    view["last_daily"] = {"age": age(snap.last_daily_run_at, now),
                          "at": stamp(snap.last_daily_run_at)} if snap.last_daily_run_at else None
    view["lock"] = "held" if snap.run_lock_held else "idle"
    view["overall"] = snap.overall_ok
    if health_mod.is_stale(snap, now=now):
        view["stale"] = f"Health snapshot is {age(snap.taken_at, now).replace(' ago', '')} old."
    view["notes"] = [w.get("category", "").replace("_", " ") for w in snap.warnings]
    return view


def _watchlist_view(conn: Any, home: Path) -> dict[str, Any]:
    symbols = sorted(scan_mod.read_watchlist(home))
    latest = {d.ticker.upper(): d for d in store.latest_decision_per_ticker(conn)}
    cards = []
    for symbol in symbols:
        d = latest.get(symbol)
        cards.append({
            "symbol": symbol,
            "rating": d.rating if d else None,
            "tone": rating_tone(d.rating) if d else "mute",
            "trade_date": d.trade_date if d else None,
            "thesis": clip(d.thesis) if d and d.thesis else None,
            "degraded": list(d.degraded_flags) if d else [],
            "asset_class": d.asset_class if d else None,
            "spark": None,   # T4.6 fills this with a close series
        })
    return {"cards": cards, "path": str(home / "watchlist.toml")}


def _scan_view(conn: Any) -> dict[str, Any] | None:
    scan = store.latest_scan(conn)
    if scan is None:
        return None
    rows = []
    for item in (scan.items or [])[:5]:
        if not isinstance(item, dict):
            continue
        rows.append({"symbol": str(item.get("symbol", "?")), "position": item.get("position"),
                     "sources": [str(s) for s in item.get("sources") or []],
                     "mentions": item.get("mentions"), "score": item.get("score")})
    return {"id": scan.id, "created_at": scan.created_at, "degraded": scan.degraded,
            "reasons": {str(k): str(v) for k, v in (scan.degraded_reasons or {}).items()},
            "rows": rows}


def _runs_view(conn: Any) -> list[dict[str, Any]]:
    out = []
    for run in store.recent_runs(conn, 8):
        out.append({"id": run.id, "kind": run.kind, "trigger": run.trigger, "status": run.status,
                    "tone": STATUS_TONE.get(run.status, "mute"), "started_at": run.started_at,
                    "duration": duration(run.started_at, run.finished_at) if run.finished_at else "running",
                    "n_decisions": run.n_decisions})
    return out


def home_context(app: FastAPI, conn: Any) -> dict[str, Any]:
    now = app.state.now()
    return {"health": _health_view(conn, now), "watchlist": _watchlist_view(conn, app.state.fork_home),
            "scan": _scan_view(conn), "runs": _runs_view(conn), "active": "home"}


# --- middleware --------------------------------------------------------------------------------

def host_allowed(host_header: str | None) -> bool:
    match = _HOST_RE.match((host_header or "").strip().lower())
    if not match:
        return False
    port = match.group("port")
    return match.group("host") in ALLOWED_HOSTS and (port is None or 0 < int(port) < 65536)


class SecurityMiddleware:
    """Pure ASGI: Host allowlist, then security headers on every response (including errors)."""

    def __init__(self, app: Callable) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        host = headers.get(b"host", b"").decode("latin-1")

        async def send_with_headers(message: dict) -> None:
            if message["type"] == "http.response.start":
                present = {k.lower() for k, _ in message["headers"]}
                message["headers"] = list(message["headers"]) + [
                    (k.lower().encode(), v.encode()) for k, v in SECURITY_HEADERS.items()
                    if k.lower().encode() not in present]
            await send(message)

        if not host_allowed(host):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            response = PlainTextResponse("Invalid Host header: this dashboard answers only on "
                                         "127.0.0.1 or localhost.", status_code=400)
            await response(scope, receive, send_with_headers)
            return
        await self.app(scope, receive, send_with_headers)


# --- factory -----------------------------------------------------------------------------------

def _include_route_modules(app: FastAPI) -> None:
    try:
        package = importlib.import_module("tradingagents.fork.dashboard.routes")
    except ModuleNotFoundError:
        return
    for info in pkgutil.iter_modules(package.__path__):
        module = importlib.import_module(f"{package.__name__}.{info.name}")
        router = getattr(module, "router", None)
        if isinstance(router, APIRouter):
            app.include_router(router)


def create_app(db_path: str | Path | None = None, fork_home: str | Path | None = None,
               results_dir: str | Path | None = None, *, now: Callable[[], datetime] | None = None) -> FastAPI:
    app = FastAPI(title="TradingAgents dashboard", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.db_path = Path(db_path) if db_path else None
    app.state.fork_home = Path(fork_home) if fork_home else default_fork_home()
    app.state.results_dir = Path(results_dir) if results_dir else _default_results_dir()
    app.state.now = now or (lambda: datetime.now(UTC))
    app.state.templates = make_environment()
    app.add_middleware(SecurityMiddleware)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request, conn: Conn) -> HTMLResponse:
        return render(request, "home.html", **home_context(request.app, conn))

    @app.exception_handler(404)
    async def not_found(request: Request, exc: Exception) -> HTMLResponse:
        return render(request, "error.html", status_code=404, code=404, title="Page not found",
                      detail="This page does not exist yet, or the address is wrong.")

    @app.exception_handler(Exception)
    async def failed(request: Request, exc: Exception) -> HTMLResponse:
        # ServerErrorMiddleware sits outside SecurityMiddleware, so set the headers here.
        response = render(request, "error.html", status_code=500, code=500, title="Something broke",
                          detail="The dashboard could not build this page. The server log has the details.")
        response.headers.update(SECURITY_HEADERS)
        return response

    _include_route_modules(app)
    return app


def _default_results_dir() -> Path:
    from tradingagents.default_config import DEFAULT_CONFIG

    return Path(DEFAULT_CONFIG["results_dir"])
