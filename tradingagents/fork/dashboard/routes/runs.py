"""T4.2: runs list, run detail and ticker history pages (read-only views over the decision log).

Every value that reaches a template is plain data built here; DB text is untrusted and only ever
leaves through Jinja autoescape. The builders tolerate malformed JSON columns (a payload of the wrong
shape renders as "no data", never as a 500).
"""

from __future__ import annotations

import math
import re
from typing import Any
from urllib.parse import urlencode, urlparse

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from tradingagents.fork import store
from tradingagents.fork.dashboard.app import (
    STATUS_TONE,
    Conn,
    clip,
    duration,
    parse_time,
    rating_tone,
    render,
)
from tradingagents.fork.store.models import RUN_KINDS, RUN_STATUSES, Run

router = APIRouter()

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
MAX_OFFSET = 1_000_000
SYMBOL_RE = re.compile(r"^[A-Za-z0-9.^=-]{1,15}$")
HISTORY_CAP = 500
TIMELINE_CAP = 60
RATING_LEVELS = ("buy", "overweight", "hold", "underweight", "sell")
RATING_LABELS = ("Buy", "Overweight", "Hold", "Underweight", "Sell")
_SQLITE_MAX_ID = 2**63 - 1


# --- small formatters --------------------------------------------------------------------------

def fmt_tokens(value: Any) -> str:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return "0"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 10_000:
        return f"{n / 1000:.0f}k"
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(n)


def fmt_ms(value: Any) -> str:
    try:
        ms = int(value)
    except (TypeError, ValueError):
        return "0ms"
    if ms < 1000:
        return f"{ms}ms"
    if ms < 60_000:
        return f"{ms / 1000:.1f}s"
    minutes, seconds = divmod(round(ms / 1000), 60)
    return f"{minutes}m {seconds:02d}s"


def fmt_pct(value: Any, signed: bool = True) -> str:
    number = _number(value)
    if number is None:
        return "-"
    return f"{number * 100:+.1f}%" if signed else f"{number * 100:.1f}%"


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _text(value: Any, limit: int = 400) -> str:
    return clip("" if value is None else str(value), limit)


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list:
    return value if isinstance(value, list) else []


def _error(request: Request, status: int, title: str, detail: str) -> HTMLResponse:
    return render(request, "error.html", status_code=status, code=status, title=title, detail=detail)


# --- /runs -------------------------------------------------------------------------------------

def _int_param(raw: str | None, default: int, low: int, high: int) -> int | None:
    """Clamp a numeric query param; None when it is not an integer."""
    if raw is None or raw == "":
        return default
    if not re.fullmatch(r"-?\d{1,12}", raw.strip()):
        return None
    return max(low, min(high, int(raw)))


def _list_runs(conn: Any, kind: str | None, status: str | None, limit: int, offset: int) -> tuple[list, int]:
    where, args = "(? IS NULL OR r.kind = ?) AND (? IS NULL OR r.status = ?)", (kind, kind, status, status)
    total = conn.execute(f"SELECT COUNT(*) FROM runs r WHERE {where}", args).fetchone()[0]
    rows = conn.execute(
        "SELECT r.*, "
        "(SELECT COUNT(*) FROM decisions d WHERE d.run_id = r.id AND d.shadow = 0) AS n_decisions, "
        "(SELECT COUNT(*) FROM decisions d WHERE d.run_id = r.id AND d.shadow = 0 AND json_valid(d.degraded_flags) "
        " AND json_array_length(d.degraded_flags) > 0) AS n_degraded, "
        "(SELECT COUNT(*) FROM role_calls c WHERE c.run_id = r.id AND c.fallback_from IS NOT NULL) AS n_fallbacks "
        f"FROM runs r WHERE {where} ORDER BY r.started_at DESC, r.id DESC LIMIT ? OFFSET ?",
        (*args, limit, offset)).fetchall()
    return rows, total


def _run_row(row: Any, now: Any) -> dict[str, Any]:
    run = Run.from_row(row)
    data = dict(row)
    finished = run.finished_at
    return {
        "id": run.id, "kind": run.kind, "trigger": run.trigger, "status": run.status,
        "tone": STATUS_TONE.get(run.status, "mute"), "started_at": run.started_at,
        "duration": duration(run.started_at, finished) if finished else "running",
        "n_decisions": run.n_decisions, "n_degraded": int(data.get("n_degraded") or 0),
        "n_fallbacks": int(data.get("n_fallbacks") or 0), "error": run.error_category,
        "fork_version": run.fork_version,
    }


def _page_url(kind: str | None, status: str | None, limit: int, offset: int) -> str:
    params: dict[str, Any] = {}
    if kind:
        params["kind"] = kind
    if status:
        params["status"] = status
    if limit != DEFAULT_LIMIT:
        params["limit"] = limit
    if offset:
        params["offset"] = offset
    return "/runs" + (f"?{urlencode(params)}" if params else "")


@router.get("/runs", response_class=HTMLResponse)
def runs_page(request: Request, conn: Conn) -> HTMLResponse:
    query = request.query_params
    kind = (query.get("kind") or "").strip() or None
    status = (query.get("status") or "").strip() or None
    if kind is not None and kind not in RUN_KINDS:
        return _error(request, 400, "Unknown run kind", f"Kind must be one of: {', '.join(RUN_KINDS)}.")
    if status is not None and status not in RUN_STATUSES:
        return _error(request, 400, "Unknown run status", f"Status must be one of: {', '.join(RUN_STATUSES)}.")
    limit = _int_param(query.get("limit"), DEFAULT_LIMIT, 1, MAX_LIMIT)
    offset = _int_param(query.get("offset"), 0, 0, MAX_OFFSET)
    if limit is None or offset is None:
        return _error(request, 400, "Bad paging value", "limit and offset must be whole numbers.")
    now = request.app.state.now()
    rows, total = _list_runs(conn, kind, status, limit, offset)
    shown = [_run_row(r, now) for r in rows]
    first = offset + 1 if shown else 0
    last = offset + len(shown)
    prev_url = _page_url(kind, status, limit, max(0, offset - limit)) if offset > 0 else None
    next_url = _page_url(kind, status, limit, offset + limit) if last < total else None
    return render(request, "runs.html", active="runs", page_title="Runs", runs=shown, total=total,
                  first=first, last=last, prev_url=prev_url, next_url=next_url, kinds=RUN_KINDS,
                  statuses=RUN_STATUSES, sel_kind=kind or "", sel_status=status or "", limit=limit,
                  filtered=bool(kind or status))


# --- /runs/{id} --------------------------------------------------------------------------------

def _role_map_view(role_map: Any) -> list[dict[str, Any]]:
    """One line per role: its chosen provider/model/effort and the fallback chain behind it."""
    out = []
    for role, spec in sorted(_dict(role_map).items(), key=lambda kv: str(kv[0])):
        spec = _dict(spec)
        chain: list[str] = []
        pending = list(_list(spec.get("fallback")))
        while pending and len(chain) < 6:
            node = _dict(pending.pop(0))
            chain.append(f"{_text(node.get('provider'), 40) or '?'}/{_text(node.get('model'), 60) or '?'}")
            pending[:0] = _list(node.get("fallback"))
        out.append({"role": _text(role, 60), "provider": _text(spec.get("provider"), 40) or "?",
                    "model": _text(spec.get("model"), 60) or "?", "effort": _text(spec.get("effort"), 20) or None,
                    "fallbacks": chain})
    return out


def _decision_view(d: Any) -> dict[str, Any]:
    flags = [_text(f, 60) for f in d.degraded_flags] if isinstance(d.degraded_flags, list) else []
    return {"id": d.id, "ticker": d.ticker, "tone": rating_tone(d.rating), "rating": d.rating,
            "trade_date": d.trade_date, "decided_at": d.decided_at, "thesis": d.thesis,
            "hash": (d.inputs_hash or "")[:12] or None, "hash_full": d.inputs_hash, "flags": flags,
            "shadow": d.shadow, "asset_class": d.asset_class, "roles": _role_map_view(d.role_map)}


def _role_calls_view(calls: list) -> tuple[list[dict], list[dict]]:
    rows, totals = [], {}
    for c in calls:
        rows.append({"role": c.role, "ticker": c.ticker, "provider": c.provider or "unknown",
                     "model": c.model or "-", "effort": c.effort, "calls": c.calls, "failures": c.failures,
                     "tin": fmt_tokens(c.input_tokens), "tout": fmt_tokens(c.output_tokens),
                     "tin_raw": c.input_tokens, "tout_raw": c.output_tokens,
                     "wall": fmt_ms(c.wall_ms), "fallback_from": c.fallback_from})
        t = totals.setdefault(c.provider or "unknown", {"provider": c.provider or "unknown", "calls": 0,
                                                        "failures": 0, "tin": 0, "tout": 0, "wall": 0,
                                                        "fallbacks": 0})
        t["calls"] += c.calls
        t["failures"] += c.failures
        t["tin"] += c.input_tokens
        t["tout"] += c.output_tokens
        t["wall"] += c.wall_ms
        t["fallbacks"] += 1 if c.fallback_from else 0
    grand_wall = sum(t["wall"] for t in totals.values()) or 1
    summary = []
    for t in sorted(totals.values(), key=lambda t: -t["wall"]):
        summary.append({**t, "tin_fmt": fmt_tokens(t["tin"]), "tout_fmt": fmt_tokens(t["tout"]),
                        "wall_fmt": fmt_ms(t["wall"]), "share": round(t["wall"] / grand_wall * 100)})
    return rows, summary


def _safe_url(value: Any) -> str | None:
    text = str(value or "")
    parsed = urlparse(text)
    return text if parsed.scheme in ("http", "https") and parsed.netloc else None


def _x_view(x: Any) -> dict[str, Any]:
    payload = _dict(x.payload)
    score = _number(payload.get("score"))
    posts = []
    for post in _list(payload.get("notable_posts")):
        post = _dict(post)
        posts.append({"author": _text(post.get("author"), 60), "ts": _text(post.get("ts"), 40),
                      "text": _text(post.get("text"), 300), "url": _safe_url(post.get("url"))})
    tone = {"ok": "pos", "withheld": "mute", "unavailable": "warn"}.get(x.status, "mute")
    return {"id": x.id, "ticker": x.ticker, "status": x.status, "tone": tone,
            "reason": (x.reason or "").replace("_", " ") or None, "cashtag": x.cashtag,
            "score": score, "score_text": f"{score:+.2f}" if score is not None else None,
            "trend": _text(payload.get("post_volume_trend"), 20) or None,
            "themes": [_text(t, 80) for t in _list(payload.get("themes"))[:20]],
            "warnings": [_text(w, 40) for w in _list(payload.get("warnings"))[:10]],
            "n_posts": len(posts), "posts": posts[:10], "fetched_at": x.fetched_at,
            "tokens": fmt_tokens(sum(v for v in _dict(x.usage).values() if isinstance(v, int) and not isinstance(v, bool)))}


def _retail_view(r: Any) -> dict[str, Any]:
    payload = _dict(r.payload)

    def part(name: str) -> dict[str, Any]:
        raw = _dict(payload.get(name))
        status = _text(raw.get("status"), 20) or "unknown"
        return {"raw": raw, "status": status,
                "tone": {"ok": "pos", "withheld": "mute", "unavailable": "warn"}.get(status, "mute"),
                "reason": (_text(raw.get("reason"), 40)).replace("_", " ") or None}

    st, rd, ape = part("stocktwits"), part("reddit"), part("apewisdom")
    ratio = _number(st["raw"].get("bullish_ratio"))
    mentions = {_text(k, 40): v for k, v in _dict(rd["raw"].get("mentions")).items()
                if isinstance(v, int) and not isinstance(v, bool)}
    return {
        "id": r.id, "ticker": r.ticker, "fetched_at": r.fetched_at,
        "stocktwits": {**st, "messages": st["raw"].get("message_count"), "bullish": st["raw"].get("bullish"),
                       "bearish": st["raw"].get("bearish"), "ratio": fmt_pct(ratio, signed=False) if ratio is not None else None},
        "reddit": {**rd, "mentions": mentions, "total": sum(mentions.values()),
                   "titles": [_text(t, 160) for t in _list(rd["raw"].get("top_titles"))[:5]]},
        "apewisdom": {**ape, "rank": ape["raw"].get("rank"), "mentions": ape["raw"].get("mentions"),
                      "delta": ape["raw"].get("mentions_delta"), "upvotes": ape["raw"].get("upvotes"),
                      "ranked": bool(ape["raw"].get("ranked"))},
    }


def _scan_view(s: Any) -> dict[str, Any]:
    reasons = {_text(k, 40): _text(v, 80) for k, v in _dict(s.degraded_reasons).items()}
    top = [_text(_dict(i).get("symbol"), 15) for i in _list(s.items)[:5]]
    return {"id": s.id, "created_at": s.created_at, "top_n": s.top_n, "degraded": s.degraded,
            "reasons": reasons, "n_items": len(_list(s.items)), "sources": sorted(_text(k, 30) for k in _dict(s.sources)),
            "top": [t for t in top if t]}


def _job_view(j: Any) -> dict[str, Any]:
    tone = {"done": "pos", "failed": "neg", "running": "info", "queued": "info"}.get(j.status, "mute")
    params = ", ".join(f"{_text(k, 30)}={_text(v, 40)}" for k, v in list(_dict(j.params).items())[:6])
    return {"id": j.id, "kind": j.kind, "status": j.status, "tone": tone, "created_at": j.created_at,
            "duration": duration(j.started_at, j.finished_at) if j.started_at and j.finished_at else "-",
            "error": j.error_category, "params": params}


def _notes_view(notes: Any) -> list[tuple[str, str]]:
    return [(_text(k, 40), _text(v, 160)) for k, v in list(_dict(notes).items())[:12]]


@router.get("/runs/{run_id}", response_class=HTMLResponse)
def run_page(request: Request, conn: Conn, run_id: str) -> HTMLResponse:
    detail = None
    if run_id.isascii() and run_id.isdigit() and len(run_id) <= 18 and int(run_id) <= _SQLITE_MAX_ID:
        detail = store.run_detail(conn, int(run_id))
    if detail is None:
        return _error(request, 404, "Run not found", "No run has this id. Open the Runs page to see what exists.")
    run = detail.run
    rows, providers = _role_calls_view(detail.role_calls)
    started = parse_time(run.started_at)
    header = {
        "id": run.id, "kind": run.kind, "trigger": run.trigger, "status": run.status,
        "tone": STATUS_TONE.get(run.status, "mute"), "started_at": run.started_at,
        "finished_at": run.finished_at, "duration": duration(run.started_at, run.finished_at) if run.finished_at else "running",
        "fork_version": run.fork_version, "upstream_version": run.upstream_version,
        "error": (run.error_category or "").replace("_", " ") or None, "age_known": started is not None,
        "notes": _notes_view(run.notes),
    }
    decisions = [_decision_view(d) for d in detail.decisions]
    fallbacks = [r for r in rows if r["fallback_from"]]
    return render(
        request, "run.html", active="runs", page_title=f"Run #{run.id}", run=header, decisions=decisions,
        role_calls=rows, providers=providers, fallbacks=fallbacks, x_payloads=[_x_view(x) for x in detail.x_payloads],
        retail=[_retail_view(r) for r in detail.retail_payloads], scans=[_scan_view(s) for s in detail.scans],
        jobs=[_job_view(j) for j in detail.jobs],
        digests=[{"id": g.id, "day": g.day, "created_at": g.created_at, "has_md": bool(g.md_path),
                  "has_html": bool(g.html_path)} for g in detail.digests],
        n_flagged=sum(1 for d in decisions if d["flags"]))


# --- /tickers/{symbol} -------------------------------------------------------------------------

def _chip(s: Any) -> dict[str, Any]:
    ret = _number(s.ret)
    tone = "mute"
    if s.hit is not None:
        tone = "pos" if s.hit else "neg"
    elif ret is not None:
        tone = "pos" if ret > 0 else "neg" if ret < 0 else "mute"
    excess = _number(s.excess)
    title = f"{s.horizon_days}-day forward return {fmt_pct(ret)}"
    if excess is not None:
        title += f", {fmt_pct(excess)} vs {_text(s.bench_ticker, 15) or 'benchmark'}"
    return {"horizon": f"{s.horizon_days}d", "ret": fmt_pct(ret), "tone": tone, "title": title,
            "hit": s.hit, "excess": fmt_pct(excess) if excess is not None else None}


def _timeline(history: list) -> dict[str, Any]:
    """Server-side SVG geometry: one marker per decision (oldest left), one row per rating level."""
    width, height, left, right, top, bottom = 780, 190, 96, 24, 18, 40
    chosen = list(reversed(history[:TIMELINE_CAP]))   # history is newest first
    row_h = (height - top - bottom) / (len(RATING_LEVELS) - 1)
    rows = [{"y": round(top + i * row_h, 1), "label": label} for i, label in enumerate(RATING_LABELS)]
    n = len(chosen)
    span = width - left - right
    points = []
    for i, d in enumerate(chosen):
        key = (d.rating or "").strip().lower()
        level = RATING_LEVELS.index(key) if key in RATING_LEVELS else 2
        x = left + span / 2 if n == 1 else left + i * span / (n - 1)
        points.append({"x": round(x, 1), "y": round(top + level * row_h, 1), "tone": rating_tone(d.rating),
                       "rating": d.rating, "date": d.trade_date, "run_id": d.run_id, "shadow": d.shadow,
                       "latest": i == n - 1,
                       "title": f"{d.trade_date}: {d.rating}" + (" (shadow)" if d.shadow else "")})
    return {"width": width, "height": height, "rows": rows, "points": points, "left": left, "right": right,
            "axis_y": height - bottom + 22, "line": " ".join(f"{p['x']},{p['y']}" for p in points if not p["shadow"]) if n > 1 else "",
            "first": points[0]["date"] if points else None, "last": points[-1]["date"] if points else None,
            "truncated": len(history) > TIMELINE_CAP, "n": n}


@router.get("/tickers/{symbol}", response_class=HTMLResponse)
def ticker_page(request: Request, conn: Conn, symbol: str) -> HTMLResponse:
    if not SYMBOL_RE.match(symbol):
        return _error(request, 404, "Ticker not found", "That is not a valid ticker symbol.")
    symbol = symbol.upper()
    history = store.ticker_history(conn, symbol, HISTORY_CAP)
    real = [d for d in history if not d.shadow]
    latest = (real or history or [None])[0]
    rows = []
    for d in history:
        rows.append({"id": d.id, "run_id": d.run_id, "trade_date": d.trade_date, "decided_at": d.decided_at,
                     "rating": d.rating, "tone": rating_tone(d.rating), "thesis": d.thesis,
                     "flags": [_text(f, 60) for f in _list(d.degraded_flags)], "shadow": d.shadow,
                     "hash": (d.inputs_hash or "")[:12] or None, "chips": [_chip(s) for s in d.settlements]})
    return render(
        request, "ticker.html", active="home", page_title=symbol, symbol=symbol, rows=rows,
        known=bool(history), asset_class=next((d.asset_class for d in history if d.asset_class), None),
        latest=({"rating": latest.rating, "tone": rating_tone(latest.rating), "trade_date": latest.trade_date,
                 "decided_at": latest.decided_at} if latest else None),
        timeline=_timeline(history), has_settlements=any(r["chips"] for r in rows),
        n_degraded=sum(1 for r in rows if r["flags"]), truncated=len(history) >= HISTORY_CAP)
