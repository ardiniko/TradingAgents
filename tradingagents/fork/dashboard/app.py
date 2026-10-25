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
import sqlite3
import threading
import types
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any

import jinja2
from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from tradingagents.fork import health as health_mod, scan as scan_mod, store
from tradingagents.fork.dashboard import prices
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
    "Referrer-Policy": "same-origin",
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

_migrate_lock = threading.Lock()


def get_conn(request: Request) -> Iterator[Any]:
    """Per-request store connection (migrated, WAL, row factory); closed afterwards.

    Why ``check_same_thread=False``: FastAPI runs a sync generator dependency's setup, the sync
    handler and the teardown each via the threadpool, and those can land on different threads. A
    default sqlite3 connection then raises ``ProgrammingError: SQLite objects created in a thread``
    intermittently (a 500). The connection is still private to one request (opened and closed
    around exactly one handler call, never shared between requests), so there is no concurrent use
    of a single connection; WAL plus ``busy_timeout`` keep many such readers safe. The schema is
    migrated once per app through ``store.connect``.
    """
    app = request.app
    target = store.db_path(app.state.db_path)
    if not getattr(app.state, "db_ready", False):
        with _migrate_lock:
            if not getattr(app.state, "db_ready", False):
                store.connect(app.state.db_path).close()
                app.state.db_ready = True
    conn = sqlite3.connect(target, timeout=store.db.BUSY_TIMEOUT_MS / 1000, isolation_level=None,
                           check_same_thread=False)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {store.db.BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA foreign_keys = ON")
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
    view: dict[str, Any] = {"present": snap is not None, "pills": [], "snapshot": snap}
    if snap is None:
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
    return view


def _banner_view(snap: Any, now: datetime) -> list[dict[str, str]]:
    # One decision point for "what needs the owner's eye": the Health page's own banner logic.
    # (late import: the routes package imports this module)
    from tradingagents.fork.dashboard.routes.health import health_banner

    return [{"tone": tone, "text": text} for tone, text in health_banner(snap, now)]


def _spark_view(symbol: str, home: Path, now: datetime) -> dict[str, Any]:
    # Same window as ``prices.sparkline_points(symbol, 30)``, but ohlcv tells us whether the cache is stale.
    today = now.date()
    n = 30
    try:
        result = prices.ohlcv(symbol, today - timedelta(days=n * 2 + 10), today,
                              cache_dir=prices.default_cache_dir(home), now=now, allow_fetch=False)
        closes = [b["close"] for b in result.bars][-n:]
        stale = result.stale
    except Exception:
        closes, stale = [], False
    return price_view(closes, refresh=stale)


def price_view(closes: list[float], error: str | None = None, refresh: bool = False) -> dict[str, Any]:
    """Template data for one card's price block (sparkline, last close, change); shared with T4.15.

    ``error`` is a price-source error category (shown as ``data-error``); ``refresh`` marks stale
    values that the block should re-fetch lazily.
    """
    if len(closes) < 2:
        return {"spark": None, "last": None, "delta": None, "delta_tone": "mute", "error": error,
                "refresh": False}
    last, prev = closes[-1], closes[-2]
    delta = (last / prev - 1) * 100 if prev else None
    tone = "mute" if delta is None or abs(delta) < 0.005 else ("pos" if delta > 0 else "neg")
    return {"spark": closes, "last": last, "delta": delta, "delta_tone": tone, "error": error,
            "refresh": refresh}


def _watchlist_view(conn: Any, home: Path, now: datetime) -> dict[str, Any]:
    symbols = sorted(scan_mod.read_watchlist(home))
    latest = {d.ticker.upper(): d for d in store.latest_decision_per_ticker(conn)}
    cards = []
    for symbol in symbols:
        d = latest.get(symbol)
        cards.append({
            **_spark_view(symbol, home, now),
            "symbol": symbol,
            "rating": d.rating if d else None,
            "tone": rating_tone(d.rating) if d else "mute",
            "trade_date": d.trade_date if d else None,
            "thesis": clip(d.thesis) if d and d.thesis else None,
            "degraded": list(d.degraded_flags) if d else [],
            "asset_class": d.asset_class if d else None,
        })
    return {"cards": cards, "path": str(home / "watchlist.toml"),
            "cached": any(c["spark"] for c in cards)}


DIGEST_NAME = re.compile(r"^\d{4}-\d{2}-\d{2}\.(?:md|html)$")


def digest_file(home: Path, name: str) -> Path | None:
    """``<home>/digests/<name>`` when ``name`` is a plain digest file name that exists there."""
    if not DIGEST_NAME.fullmatch(name):
        return None
    root = (home / "digests").resolve()
    path = (root / name).resolve()
    return path if path.parent == root and path.is_file() else None


def _digest_view(conn: Any, home: Path) -> dict[str, Any] | None:
    try:
        row = store.latest_digest(conn)
    except Exception:
        return None
    if row is None:
        return None
    for stored in (row.html_path, row.md_path):
        name = Path(stored).name if stored else ""
        if digest_file(home, name):
            return {"day": row.day, "href": f"/digests/{name}"}
    return None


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
    health = _health_view(conn, now)
    return {"health": health, "banner": _banner_view(health.pop("snapshot", None), now),
            "watchlist": _watchlist_view(conn, app.state.fork_home, now),
            "digest": _digest_view(conn, app.state.fork_home),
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
        if (headers.get(b"sec-fetch-site") == b"cross-site"
                and headers.get(b"sec-fetch-mode") != b"navigate"):
            # a page on another site driving this dashboard (fetch, form post, image, ...): only a
            # plain top-level navigation (a link or bookmark) is allowed through
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            response = PlainTextResponse("Cross-site request refused.", status_code=403)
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
    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        # Start the job worker at boot so queued jobs never wait for someone to open /jobs.
        # (late import: the routes package imports this module)
        from tradingagents.fork.dashboard.routes import jobs as job_routes

        # (ensure_worker starts nothing unless TRADINGAGENTS_DASHBOARD_JOBS=1)
        if job_routes.AUTOSTART:
            job_routes.ensure_worker(types.SimpleNamespace(app=app))
        try:
            yield
        finally:
            worker = getattr(app.state, "job_worker", None)
            if worker is not None:
                with contextlib.suppress(Exception):
                    worker.stop(timeout=45)   # a daily child needs up to 3 * KILL_GRACE to clean up

    app = FastAPI(title="TradingAgents dashboard", docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=lifespan)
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

    @app.get("/digests/{name}")
    def digest(request: Request, name: str):
        # Only <fork home>/digests/YYYY-MM-DD.(md|html); everything else is a 404 (no traversal).
        path = digest_file(request.app.state.fork_home, name)
        if path is None:
            return render(request, "error.html", status_code=404, code=404, title="Digest not found",
                          detail="No digest file by that name.")
        if path.suffix == ".md":
            return FileResponse(path, media_type="text/plain; charset=utf-8")
        # The generated HTML digest is self-contained: allow its inline style, forbid script/network.
        return FileResponse(path, media_type="text/html; charset=utf-8", headers={
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
                                       "frame-ancestors 'none'; sandbox"})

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
