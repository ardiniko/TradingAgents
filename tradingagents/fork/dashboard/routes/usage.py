"""``/usage``: provider usage, the X-provider day table, the role map in effect, failures, cost hints.

Data (all read-only, grouped by the UTC start day of the owning run, as ``store.usage_by_day_provider``):

* ``role_calls`` joined to ``runs``: chatgpt, claude_code and grok_build calls. Rows whose role is
  ``x_fetch`` (T2.9) are the per-ticker Grok X fetches and feed the "Grok X" card instead.
* ``x_payloads.usage``: the X fetch token counts. Used for a day only when that day has no ``x_fetch``
  role rows, so a fetch is never counted twice once T2.9 lands.
* ``scans.usage`` (falling back to ``scans.sources.grok_x.usage``): the scan's Grok X-buzz call.

The role map is resolved the way ``roles.llm_for`` does it: ``config.load_fork_config`` over the
default config and ``os.environ`` (DEFAULT_ROLE_MAP, then ``config["fork"]["roles"]``, then
``TRADINGAGENTS_ROLE_<ROLE>`` overrides), with the fork switch forced on so the map is always shown.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from tradingagents.fork.config import ENV_FLAG, load_fork_config
from tradingagents.fork.providers import registry
from tradingagents.fork.roles import DEFAULT_ROLE_MAP, ROLES, TOOL_ROLES, RoleSpec

from ..app import Conn, render

router = APIRouter()

DEFAULT_DAYS, MIN_DAYS, MAX_DAYS = 14, 1, 90
WINDOWS = (7, 14, 30, 90)
GROK_DAILY_ESTIMATE = 600_000   # DECISIONS #44: daily scan + 10 X fetches, measured
X_ROLE = "x_fetch"

CARDS = (
    ("chatgpt", "ChatGPT", "gpt models on the ChatGPT Pro plan"),
    ("claude_code", "Claude Code", "claude -p on the Max plan"),
    ("grok_build", "Grok Build", "grok -p text calls (sentiment analyst)"),
    ("grok_x", "Grok X", "per-ticker X fetch plus the scan's X-buzz call"),
)
CARD_KEYS = tuple(key for key, _, _ in CARDS)


@dataclass
class Agg:
    calls: int = 0
    failures: int = 0
    tin: int = 0
    tout: int = 0
    wall_ms: int = 0

    def add(self, calls: int = 0, failures: int = 0, tin: int = 0, tout: int = 0, wall_ms: int = 0) -> None:
        self.calls += calls
        self.failures += failures
        self.tin += tin
        self.tout += tout
        self.wall_ms += wall_ms


# --- formatting ---------------------------------------------------------------------------------

def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def fmt_count(value: int) -> str:
    return f"{value:,}"


def fmt_tokens(value: int) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:.2f}M"
    if value >= 100_000:
        return f"{value / 1000:.0f}k"
    if value >= 1000:
        return f"{value / 1000:.1f}".removesuffix(".0") + "k"
    return str(value)


def fmt_wall(ms: int) -> str:
    seconds = round(ms / 1000)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60:02d}s"
    return f"{seconds // 3600}h {seconds % 3600 // 60:02d}m"


def _loads(text: str | None) -> Any:
    try:
        return json.loads(text) if text else None
    except (TypeError, ValueError):
        return None


def _usage_dict(value: Any) -> dict[str, int]:
    if not isinstance(value, Mapping):
        return {}
    return {"tin": _int(value.get("input_tokens")), "tout": _int(value.get("output_tokens")),
            "wall_ms": _int(value.get("wall_ms"))}


# --- role map -----------------------------------------------------------------------------------

def _tool_capable(provider: str) -> bool | None:
    try:
        return registry.capabilities(provider).supports_tools
    except ValueError:
        return None   # a provider the registry does not know


def _spec_view(spec: RoleSpec, *, tool_role: bool) -> dict[str, Any]:
    capable = _tool_capable(spec.provider)
    return {"provider": spec.provider, "model": spec.model, "effort": spec.effort,
            "problem": ("unknown provider" if capable is None else
                        "cannot call tools" if tool_role and not capable else None)}


def _same(a: RoleSpec, b: RoleSpec) -> bool:
    return (a.provider, a.model, a.effort, [(f.provider, f.model) for f in a.fallback]) == (
        b.provider, b.model, b.effort, [(f.provider, f.model) for f in b.fallback])


def role_map_view(config: Mapping[str, Any], environ: Mapping[str, str]) -> dict[str, Any]:
    """The role map ``llm_for`` would use, with the fork switch forced on so it always renders."""
    view: dict[str, Any] = {"enabled": load_fork_config_safe(config, environ) is not None,
                            "error": None, "rows": []}
    try:
        loaded = load_fork_config(config, {**environ, ENV_FLAG: "1"})
    except ValueError as exc:   # a malformed override: llm_for would raise the same message
        view["error"] = str(exc)
        return view
    for role in ROLES:
        spec = loaded.roles[role]
        tool_role = role in TOOL_ROLES
        fallbacks = []
        for candidate in spec.fallback:
            item = _spec_view(candidate, tool_role=tool_role)
            item["skipped"] = bool(item["problem"])   # llm_for never falls back to a toolless provider
            fallbacks.append(item)
        view["rows"].append({
            "role": role, "tool": tool_role, "primary": _spec_view(spec, tool_role=tool_role),
            "fallbacks": fallbacks,
            "overridden": not _same(spec, DEFAULT_ROLE_MAP[role]),
        })
    return view


def load_fork_config_safe(config: Mapping[str, Any], environ: Mapping[str, str]):
    try:
        return load_fork_config(config, environ)
    except ValueError:
        return None


# --- data ---------------------------------------------------------------------------------------

def window_days(today: datetime, days: int) -> list[str]:
    start = today.date() - timedelta(days=days - 1)
    return [(start + timedelta(days=i)).isoformat() for i in range(days)]


def usage_view(conn: Any, now: datetime, days: int) -> dict[str, Any]:
    day_list = window_days(now, days)
    first, today = day_list[0], day_list[-1]
    per: dict[str, dict[str, Agg]] = {k: {d: Agg() for d in day_list} for k in CARD_KEYS}
    fb_in = dict.fromkeys(CARD_KEYS, 0)
    fb_out = dict.fromkeys(CARD_KEYS, 0)
    models: dict[str, set[str]] = {k: set() for k in CARD_KEYS}
    other = Agg()
    fetch_day = {d: Agg() for d in day_list}     # Grok X, per-ticker fetches
    buzz_day = {d: Agg() for d in day_list}      # Grok X, scan buzz calls
    role_fetch_days: set[str] = set()
    opus_today = 0
    grok_today = 0

    for row in conn.execute(
        "SELECT substr(r.started_at, 1, 10) AS day, c.role, c.provider, c.model, c.calls, c.failures, "
        "c.input_tokens, c.output_tokens, c.wall_ms, c.fallback_from FROM role_calls c "
        "JOIN runs r ON r.id = c.run_id WHERE substr(r.started_at, 1, 10) >= ? "
        "AND substr(r.started_at, 1, 10) <= ?", (first, today)):
        day, role, provider, model = row["day"], row["role"], row["provider"] or "", row["model"]
        vals = {"calls": _int(row["calls"]), "failures": _int(row["failures"]), "tin": _int(row["input_tokens"]),
                "tout": _int(row["output_tokens"]), "wall_ms": _int(row["wall_ms"])}
        if role == X_ROLE:
            key = "grok_x"
            role_fetch_days.add(day)
            fetch_day[day].add(**vals)
        else:
            key = provider if provider in CARD_KEYS else None
        if key is None:
            other.add(**vals)
            continue
        per[key][day].add(**vals)
        if model:
            models[key].add(model)
        if row["fallback_from"] and role != X_ROLE:
            fb_in[key] += 1
            if row["fallback_from"] in fb_out:
                fb_out[row["fallback_from"]] += 1
        if day == today:
            if key == "claude_code" and "opus" in (model or "").lower():
                opus_today += vals["calls"]
            if key in ("grok_build", "grok_x"):
                grok_today += vals["tin"] + vals["tout"]

    categories: dict[tuple[str, str], int] = {}

    def categorise(category: str | None, source: str) -> None:
        label = (category or "uncategorised").strip() or "uncategorised"
        categories[(label, source)] = categories.get((label, source), 0) + 1

    for row in conn.execute(
        "SELECT COALESCE(substr(r.started_at, 1, 10), substr(p.fetched_at, 1, 10)) AS day, p.status, p.reason, "
        "p.usage FROM x_payloads p LEFT JOIN runs r ON r.id = p.run_id "
        "WHERE p.usage IS NOT NULL AND COALESCE(substr(r.started_at, 1, 10), substr(p.fetched_at, 1, 10)) >= ? "
        "AND COALESCE(substr(r.started_at, 1, 10), substr(p.fetched_at, 1, 10)) <= ?", (first, today)):
        usage = _usage_dict(_loads(row["usage"]))
        failed = row["status"] != "ok"
        if failed:
            categorise(row["reason"], "X fetch")
        if row["day"] in role_fetch_days or not usage:
            continue   # already counted from role_calls (T2.9), or no usable usage
        fetch_day[row["day"]].add(calls=1, failures=int(failed), **usage)
        per["grok_x"][row["day"]].add(calls=1, failures=int(failed), **usage)
        if row["day"] == today:
            grok_today += usage.get("tin", 0) + usage.get("tout", 0)

    for row in conn.execute(
        "SELECT COALESCE(substr(r.started_at, 1, 10), substr(s.created_at, 1, 10)) AS day, s.usage, s.sources, "
        "s.degraded_reasons FROM scans s LEFT JOIN runs r ON r.id = s.run_id "
        "WHERE COALESCE(substr(r.started_at, 1, 10), substr(s.created_at, 1, 10)) >= ? "
        "AND COALESCE(substr(r.started_at, 1, 10), substr(s.created_at, 1, 10)) <= ?", (first, today)):
        sources, reasons = _loads(row["sources"]), _loads(row["degraded_reasons"])
        sources = sources if isinstance(sources, dict) else {}
        reasons = reasons if isinstance(reasons, dict) else {}
        for source, reason in reasons.items():
            categorise(str(reason), f"scan {source}")
        x_src = sources.get("grok_x") if isinstance(sources.get("grok_x"), dict) else {}
        raw = _loads(row["usage"])
        raw = raw.get("grok_x") if isinstance(raw, dict) and isinstance(raw.get("grok_x"), dict) else raw
        usage = _usage_dict(raw) or _usage_dict(x_src.get("usage"))
        if not usage.get("wall_ms"):
            usage["wall_ms"] = _int(x_src.get("wall_ms"))
        attempted = x_src.get("status") in ("ok", "unavailable") or any(usage.get(k) for k in ("tin", "tout"))
        if not attempted:
            continue
        failed = int(x_src.get("status") == "unavailable" or "grok_x" in reasons)
        usage = {"tin": 0, "tout": 0, "wall_ms": 0, **usage}
        buzz_day[row["day"]].add(calls=1, failures=failed, **usage)
        per["grok_x"][row["day"]].add(calls=1, failures=failed, **usage)
        if row["day"] == today:
            grok_today += usage["tin"] + usage["tout"]

    for row in conn.execute(
        "SELECT error_category AS category, COUNT(*) AS n FROM runs WHERE status = 'failed' "
        "AND substr(started_at, 1, 10) >= ? AND substr(started_at, 1, 10) <= ? GROUP BY error_category",
        (first, today)):
        for _ in range(row["n"]):
            categorise(row["category"], "run")

    cards = []
    for key, label, blurb in CARDS:
        total = Agg()
        for agg in per[key].values():
            total.add(agg.calls, agg.failures, agg.tin, agg.tout, agg.wall_ms)
        series = [per[key][d].calls for d in day_list]
        cards.append({
            "key": key, "label": label, "blurb": blurb, "calls": total.calls, "failures": total.failures,
            "tin": fmt_tokens(total.tin), "tout": fmt_tokens(total.tout), "wall": fmt_wall(total.wall_ms),
            "tin_raw": total.tin, "tout_raw": total.tout, "fb_in": fb_in[key], "fb_out": fb_out[key],
            "series": series, "models": sorted(models[key]), "active": total.calls > 0,
            "tone": "neg" if total.failures and total.failures * 2 >= max(total.calls, 1) else
                    "warn" if total.failures else "pos" if total.calls else "mute",
        })

    x_days = []
    for d in reversed(day_list):
        f, b = fetch_day[d], buzz_day[d]
        if f.calls or b.calls:
            x_days.append({
                "day": d, "fetches": f.calls, "buzz": b.calls, "failures": f.failures + b.failures,
                "tin": fmt_count(f.tin + b.tin), "tout": fmt_count(f.tout + b.tout),
                "wall": fmt_wall(f.wall_ms + b.wall_ms), "today": d == today,
            })
    matrix = []
    for d in reversed(day_list):
        counts = [per[k][d].calls for k in CARD_KEYS]
        if any(counts):
            matrix.append({"day": d, "counts": counts, "total": sum(counts), "today": d == today})

    failures_total = sum(c["failures"] for c in cards) + other.failures
    ratio = grok_today / GROK_DAILY_ESTIMATE
    cost = {
        "grok_tokens": grok_today, "grok_tokens_fmt": fmt_tokens(grok_today),
        "estimate_fmt": fmt_tokens(GROK_DAILY_ESTIMATE), "pct": round(ratio * 100),
        "bar": min(round(ratio * 100), 100), "over": ratio > 1,
        "tone": "neg" if ratio > 1 else "warn" if ratio >= 0.7 else "info",
        "opus_today": opus_today,
    }
    cats = [{"category": c.replace("_", " "), "source": s, "count": n}
            for (c, s), n in sorted(categories.items(), key=lambda kv: (-kv[1], kv[0]))]
    return {
        "days": days, "day_list": day_list, "first": first, "today": today, "cards": cards,
        "matrix_cols": ["Day", *(f">{lbl}" for _, lbl, _ in CARDS), ">Total"], "x_days": x_days, "matrix": matrix,
        "cost": cost, "categories": cats, "failures_total": failures_total,
        "other_calls": other.calls, "any": any(c["active"] for c in cards) or other.calls > 0,
    }


def _default_config() -> Mapping[str, Any]:
    from tradingagents.default_config import DEFAULT_CONFIG

    return DEFAULT_CONFIG


# --- route --------------------------------------------------------------------------------------

def parse_days(raw: str | None) -> int | None:
    if raw is None:
        return DEFAULT_DAYS
    try:
        value = int(raw.strip())
    except ValueError:
        return None
    return value if MIN_DAYS <= value <= MAX_DAYS else None


@router.get("/usage", response_class=HTMLResponse)
def usage_page(request: Request, conn: Conn, days: str | None = None) -> HTMLResponse:
    window = parse_days(days)
    if window is None:
        return render(request, "error.html", status_code=422, code=422, title="Invalid window",
                      detail=f"days must be a whole number from {MIN_DAYS} to {MAX_DAYS}.")
    now = request.app.state.now()
    view = usage_view(conn, now, window)
    roles = role_map_view(_default_config(), os.environ)
    return render(request, "usage.html", active="usage", page_title="Usage", u=view, roles=roles,
                  windows=WINDOWS, estimate=GROK_DAILY_ESTIMATE)
