"""Health page, ``/api/health`` and the guarded "Refresh" action (T4.4).

``health_banner(snapshot, now)`` is the one place that decides which health problems are worth a
banner; the home page reuses it. Refresh is the dashboard's only write besides jobs, so it checks
``Origin``/``Sec-Fetch-Site`` (a foreign page cannot make the browser trigger it) and is debounced
to one snapshot per ``REFRESH_COOLDOWN`` seconds. Snapshots only ever hold whitelisted fields
(``health.py``), so the JSON output carries no secrets.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from tradingagents.fork import doctor, health as health_mod
from tradingagents.fork.dashboard.app import (
    ALLOWED_HOSTS,
    NAV,
    Conn,
    age,
    human_delta,
    parse_time,
    render,
    stamp,
)
from tradingagents.fork.store.models import HealthSnapshot as StoredSnapshot

router = APIRouter()

REFRESH_COOLDOWN = timedelta(seconds=30)
HISTORY_LIMIT = 20
TESTED = {"claude": doctor.TESTED_CLAUDE_VERSION, "grok": doctor.TESTED_GROK_VERSION}
PROVIDERS = ("chatgpt", "claude", "grok")

# Test hook: what ``health.snapshot`` runs. ``None`` means the real ``doctor.collect``.
COLLECTOR: Callable[..., dict] | None = None
_refresh_lock = threading.Lock()

Banner = list[tuple[str, str]]


def _label(category: str | None) -> str:
    return (category or "").replace("_", " ")


def _trading_days_since(then: datetime, now: datetime) -> int:
    """Weekdays in the half-open range (then.date, now.date]."""
    count, day = 0, then.date()
    while day < now.date():
        day += timedelta(days=1)
        count += day.weekday() < 5
    return count


def _expiry(snap: health_mod.HealthSnapshot, now: datetime) -> dict[str, Any] | None:
    grok = snap.subscriptions.get("grok")
    expires = parse_time(grok.expires_at) if grok else None
    if expires is None:
        return None
    left = expires - now
    if left.total_seconds() <= 0:
        return {"tone": "neg", "text": "Grok login expired", "short": "expired", "soon": True}
    soon = left <= health_mod.GROK_EXPIRY_SOON
    return {"tone": "warn" if soon else "mute", "soon": soon, "short": f"in {human_delta(left)}",
            "text": f"Grok login expires in {human_delta(left)}"}


def untested_versions(snap: health_mod.HealthSnapshot) -> dict[str, str]:
    """{cli: found version} for CLIs whose version differs from the doctor's tested pin."""
    out = {name: sub.version for name, pin in TESTED.items()
           if (sub := snap.subscriptions.get(name)) and sub.version and sub.version != pin}
    for warning in snap.warnings:
        if warning.get("category") == "untested_cli_version" and warning.get("name") in TESTED:
            out.setdefault(warning["name"], str(warning.get("version", "unknown")))
    return out


def health_banner(snapshot: health_mod.HealthSnapshot | None, now: datetime) -> Banner:
    """(tone, text) items for everything on the health side that needs the owner's eye.

    Tones are ``neg`` (act now) and ``warn`` (soon). An empty list means all clear. Order: Grok
    login, subscriptions, last daily run, snapshot age, untested CLI versions.
    """
    if snapshot is None:
        return [("warn", "No health snapshot recorded yet. Press Refresh to take one.")]
    items: Banner = []
    expiry = _expiry(snapshot, now)
    if expiry and expiry["soon"]:
        items.append((expiry["tone"], expiry["text"]))
    if snapshot.error_category:
        items.append(("neg", f"The health check itself failed ({_label(snapshot.error_category)})."))
    for name in PROVIDERS:
        sub = snapshot.subscriptions.get(name)
        if sub is not None and not sub.ok:
            why = _label(sub.error_category) or ("not logged in" if not sub.logged_in else "live check failed")
            items.append(("neg", f"{name} is not ok: {why}"))
    last_daily = parse_time(snapshot.last_daily_run_at)
    if last_daily is None:
        items.append(("warn", "No daily run recorded yet."))
    elif _trading_days_since(last_daily, now) >= 2:
        items.append(("warn", f"Last daily run was {age(snapshot.last_daily_run_at, now)}; "
                              "it should run every trading day."))
    if health_mod.is_stale(snapshot, now=now):
        items.append(("warn", f"Health snapshot is {age(snapshot.taken_at, now).replace(' ago', '')} old."))
    for name, version in untested_versions(snapshot).items():
        items.append(("warn", f"{name} CLI {version} is untested (tested: {TESTED[name]})."))
    return items


# --- view models --------------------------------------------------------------------------------

def _subscription_view(name: str, sub: health_mod.SubscriptionHealth | None, now: datetime) -> dict[str, Any]:
    if sub is None:
        return {"name": name, "tone": "mute", "state": "unknown", "present": False}
    expires = parse_time(sub.expires_at)
    expiry = None
    if expires is not None:
        left = expires - now
        expired = left.total_seconds() <= 0
        soon = not expired and left <= health_mod.GROK_EXPIRY_SOON
        expiry = {"at": stamp(sub.expires_at), "tone": "neg" if expired else "warn" if soon else "mute",
                  "text": "expired" if expired else f"in {human_delta(left)}"}
    pin = TESTED.get(name)
    live = {"ok": ("pos", "passed"), "failed": ("neg", "failed")}.get(sub.live or "", ("mute", "skipped"))
    return {
        "name": name, "present": True, "ok": sub.ok, "logged_in": sub.logged_in,
        "tone": "pos" if sub.ok else "neg",
        "state": "ok" if sub.ok else "logged out" if not sub.logged_in else "problem",
        "version": sub.version, "pin": pin,
        "untested": bool(pin and sub.version and sub.version != pin),
        "expiry": expiry, "error": _label(sub.error_category) or None,
        "live": live if sub.live else None,
    }


def _warning_text(warning: dict) -> str:
    category = warning.get("category")
    if category == "api_key_in_environment":
        names = ", ".join(str(n) for n in warning.get("names") or []) or "an API key"
        return f"{names} is set in the environment, so a CLI may bill the API instead of the subscription."
    if category == "untested_cli_version":
        return f"{warning.get('name', 'a')} CLI {warning.get('version', 'unknown')} differs from the tested version."
    return _label(str(category)) or "unknown warning"


def _history(conn: Any, now: datetime) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM health_snapshots ORDER BY taken_at DESC, id DESC LIMIT ?",
                        (HISTORY_LIMIT,)).fetchall()
    out = []
    for raw in rows:
        stored = StoredSnapshot.from_row(raw)
        payload = stored.payload if isinstance(stored.payload, dict) else {}
        subs = payload.get("subscriptions") if isinstance(payload.get("subscriptions"), dict) else {}
        dots = []
        for name in PROVIDERS:
            row = subs.get(name)
            if not isinstance(row, dict):
                dots.append({"name": name, "tone": "mute", "state": "unknown"})
                continue
            good = row.get("logged_in") is True and not row.get("error_category") and row.get("live") != "failed"
            dots.append({"name": name, "tone": "pos" if good else "neg", "state": "ok" if good else "problem"})
        out.append({"taken_at": stored.taken_at, "age": age(stored.taken_at, now), "ok": stored.ok, "dots": dots,
                    "locked": bool(payload.get("run_lock_held")),
                    "problem": _label(payload.get("error_category")) or None})
    return out


def panel_context(conn: Any, now: datetime, notice: tuple[str, str] | None = None) -> dict[str, Any]:
    try:
        snap = health_mod.latest(conn)
    except Exception:   # a corrupt row must not take the page down
        snap = None
    view: dict[str, Any] = {"present": snap is not None, "notice": notice, "tested": TESTED}
    view["banner"] = [{"tone": tone, "text": text} for tone, text in health_banner(snap, now)]
    view["history"] = _history(conn, now)
    if snap is not None:
        view.update(
            taken_at=snap.taken_at, taken_age=age(snap.taken_at, now), taken_stamp=stamp(snap.taken_at),
            overall_ok=snap.overall_ok, error=_label(snap.error_category) or None,
            subs=[_subscription_view(n, snap.subscriptions.get(n), now) for n in PROVIDERS],
            lock="held" if snap.run_lock_held else "idle",
            last_daily={"age": age(snap.last_daily_run_at, now), "stamp": stamp(snap.last_daily_run_at)}
            if snap.last_daily_run_at else None,
            stale=health_mod.is_stale(snap, now=now),
            warnings=[_warning_text(w) for w in snap.warnings])
    return view


def render_panel(request: Request, conn: Any, notice: tuple[str, str] | None = None) -> HTMLResponse:
    """Just the ``panel`` block (the htmx swap target), rendered with the page's own template."""
    now = request.app.state.now()
    template = request.app.state.templates.get_template("health.html")
    context = {"request": request, "nav": NAV, "now": now, "active": "health", "page_title": "Health",
               "h": panel_context(conn, now, notice)}
    html = "".join(template.blocks["panel"](template.new_context(context)))
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


# --- security -----------------------------------------------------------------------------------

def origin_allowed(request: Request) -> bool:
    """True for same-origin browser requests and for clients that send no browser headers at all."""
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site is not None and fetch_site not in ("same-origin", "none"):
        return False
    origin = request.headers.get("origin")
    if origin is None:
        return True
    try:
        parts = urlsplit(origin)
        host = (parts.hostname or "").lower()
    except ValueError:
        return False
    return (parts.scheme == "http" and host in ALLOWED_HOSTS
            and parts.netloc.lower() == request.headers.get("host", "").lower())


# --- routes -------------------------------------------------------------------------------------

@router.get("/health", response_class=HTMLResponse)
def health_page(request: Request, conn: Conn) -> HTMLResponse:
    h = panel_context(conn, request.app.state.now())
    return render(request, "health.html", h=h, active="health", page_title="Health")


@router.post("/health/refresh", response_class=HTMLResponse)
def refresh(request: Request, conn: Conn) -> HTMLResponse:
    if not origin_allowed(request):
        return PlainTextResponse("Cross-origin request refused.", status_code=403)
    now = request.app.state.now()
    with _refresh_lock:
        last = getattr(request.app.state, "health_refreshed_at", None)
        if last is not None and now - last < REFRESH_COOLDOWN:
            wait = max(1, int((REFRESH_COOLDOWN - (now - last)).total_seconds()) + 1)
            return render_panel(request, conn, ("info", f"Snapshot is fresh. Wait {wait}s before refreshing again."))
        request.app.state.health_refreshed_at = now
    snap = health_mod.snapshot(conn, now=now.astimezone(UTC), collector=COLLECTOR)
    notice = ("warn", "The health check failed to run. The snapshot records the failure category.") \
        if snap.error_category else ("pos", "Snapshot refreshed.")
    return render_panel(request, conn, notice)


@router.get("/api/health")
def api_health(request: Request, conn: Conn) -> JSONResponse:
    now = request.app.state.now()
    try:
        snap = health_mod.latest(conn)
    except Exception:
        snap = None
    body = {"snapshot": asdict(snap) if snap else None, "stale": health_mod.is_stale(snap, now=now),
            "banner": [{"tone": t, "text": x} for t, x in health_banner(snap, now)]}
    return JSONResponse(body, headers={"Cache-Control": "no-store"})
