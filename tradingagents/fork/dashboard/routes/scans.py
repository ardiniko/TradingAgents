"""Scan history (``/scans``) and a single scan's full ranking (``/scans/{id}``) (T4.4).

Everything in a scan row is untrusted (narratives are model text, symbols come from posts): values are
coerced to plain types here and only reach HTML through Jinja autoescape. The scan's markdown and
JSON files are served as ``text/plain`` and only from inside ``<fork_home>/scans``.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse

from tradingagents.fork import scan as scan_mod
from tradingagents.fork.dashboard.app import Conn, human_delta, render
from tradingagents.fork.store.models import Scan

router = APIRouter()

PAGE_SIZE = 20
MAX_FILE_BYTES = 5_000_000
SOURCE_ORDER = ("apewisdom", "stocktwits", "grok_x")
SOURCE_TONE = {"ok": "pos", "unavailable": "neg", "skipped": "mute", "not_used": "mute"}
SCORE_MIN, SCORE_MAX = -0.6, 1.0          # 0.6 * ape(-1..1) + 0.4 * x(0..1)
BAR_W, BAR_ZERO = 160, 60                 # SVG units; zero sits at 60 so negative scores have room


# --- coercion helpers (stored JSON may be anything) -------------------------------------------------

def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _num(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _text(value: Any, limit: int = 400) -> str:
    text = " ".join(str(value).split()) if value is not None else ""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def wall(ms: int | None) -> str:
    if ms is None:
        return "—"
    return f"{ms}ms" if ms < 1000 else (f"{ms // 1000}s" if ms < 90_000 else human_delta(timedelta(milliseconds=ms)))


def _page(request: Request) -> int:
    try:
        return max(1, int(request.query_params.get("page", "1")))
    except ValueError:
        return 1


# --- view models ----------------------------------------------------------------------------------

def sources_view(scan: Scan) -> list[dict[str, Any]]:
    raw = scan.sources if isinstance(scan.sources, dict) else {}
    names = [n for n in SOURCE_ORDER if n in raw] + sorted(str(n) for n in raw if n not in SOURCE_ORDER)
    out = []
    for name in names:
        info = _dict(raw.get(name))
        status = _text(info.get("status") or "unknown", 30)
        usage = {k: v for k, v in _dict(info.get("usage")).items() if isinstance(k, str) and _int(v) is not None}
        out.append({
            "name": _text(name, 40), "tone": SOURCE_TONE.get(status, "mute"), "state": status.replace("_", " "),
            "reason": _text(info.get("reason"), 80).replace("_", " ") or None,
            "detail": _text(info.get("detail"), 200) or None,
            "wall": wall(_int(info.get("wall_ms"))) if _int(info.get("wall_ms")) is not None else None,
            "usage": usage})
    return out


def usage_view(scan: Scan) -> dict[str, Any] | None:
    """Grok usage: the scan's own ``usage`` if recorded, else the grok_x source's."""
    raw = _dict(scan.usage)
    grok = _dict(_dict(scan.sources).get("grok_x"))
    if not raw:
        raw = _dict(grok.get("usage"))
    ints = {k: v for k, v in raw.items() if isinstance(k, str) and _int(v) is not None}
    wall_ms = _int(raw.get("wall_ms"))
    wall_ms = wall_ms if wall_ms is not None else _int(grok.get("wall_ms"))
    if not ints and wall_ms is None:
        return None
    total = sum(ints.get(k, 0) for k in ("input_tokens", "output_tokens"))
    return {"tokens": tokens(total), "total": total, "wall": wall(wall_ms), "fields": ints}


def reasons_view(scan: Scan) -> list[tuple[str, str]]:
    return [(_text(k, 40), _text(v, 120).replace("_", " ")) for k, v in _dict(scan.degraded_reasons).items()]


def bar_view(score: float | None) -> dict[str, Any] | None:
    if score is None:
        return None
    clamped = max(SCORE_MIN, min(SCORE_MAX, score))
    width = abs(clamped) * 100
    x = BAR_ZERO if clamped >= 0 else BAR_ZERO - width
    return {"x": f"{x:.1f}", "w": f"{width:.1f}", "zero": BAR_ZERO, "total": BAR_W,
            "tone": "neg" if clamped < 0 else "ice"}


def _signed(value: int | None) -> str | None:
    return None if value is None else f"{value:+d}"


def rows_view(scan: Scan, unknown: set[str]) -> list[dict[str, Any]]:
    rows = []
    for index, item in enumerate(scan.items if isinstance(scan.items, list) else [], 1):
        if not isinstance(item, dict):
            continue
        symbol = _text(item.get("symbol") or "?", 20)
        score = _num(item.get("score"))
        sources = item.get("sources")
        rows.append({
            "position": _int(item.get("position")) or index, "symbol": symbol,
            "asset_class": _text(item.get("asset_class"), 20) or None,
            "unknown": item.get("asset_class") == "unknown" or symbol in unknown,
            "sources": [_text(s, 30) for s in sources] if isinstance(sources, list) else [],
            "mentions": _int(item.get("mentions")), "prev": _int(item.get("mentions_24h_ago")),
            "delta": _signed(_int(item.get("mentions_delta"))), "delta_n": _int(item.get("mentions_delta")),
            "ape_rank": _int(item.get("ape_rank")), "x_rank": _int(item.get("x_rank")),
            "score": score, "bar": bar_view(score), "narrative": _text(item.get("narrative"), 400) or None})
    return rows


def _scans_dir(request: Request) -> Path:
    return (request.app.state.fork_home / "scans").resolve()


def scan_file(request: Request, scan: Scan, kind: str) -> Path | None:
    """The scan's md/json file if it exists inside the scans dir; else None."""
    raw = {"md": scan.md_path, "json": scan.json_path}.get(kind)
    if not raw:
        return None
    try:
        path = Path(raw).resolve()
        path.relative_to(_scans_dir(request))
        return path if path.is_file() and path.stat().st_size <= MAX_FILE_BYTES else None
    except (OSError, ValueError, RuntimeError):
        return None


def scan_document(request: Request, scan: Scan) -> dict:
    """The parsed scan JSON file (for ``ranking`` and ``analyses``), or {}."""
    path = scan_file(request, scan, "json")
    if path is None:
        return {}
    try:
        return _dict(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


def get_scan(conn: Any, raw_id: str) -> Scan:
    if not raw_id.isascii() or not raw_id.isdigit():
        raise HTTPException(404)
    row = conn.execute("SELECT * FROM scans WHERE id = ?", (int(raw_id),)).fetchone()
    if row is None:
        raise HTTPException(404)
    return Scan.from_row(row)


# --- routes ---------------------------------------------------------------------------------------

@router.get("/scans", response_class=HTMLResponse)
def scans_list(request: Request, conn: Conn) -> HTMLResponse:
    total = conn.execute("SELECT COUNT(*) FROM scans").fetchone()[0]
    pages = max(1, -(-total // PAGE_SIZE))
    page = min(_page(request), pages)
    cursor = conn.execute("SELECT * FROM scans ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                          (PAGE_SIZE, (page - 1) * PAGE_SIZE))
    items = []
    for raw in cursor.fetchall():
        scan = Scan.from_row(raw)
        items.append({
            "id": scan.id, "created_at": scan.created_at, "top_n": _int(scan.top_n),
            "n_rows": len(scan.items) if isinstance(scan.items, list) else 0, "degraded": bool(scan.degraded),
            "reasons": reasons_view(scan), "sources": sources_view(scan), "usage": usage_view(scan),
            "run_id": scan.run_id})
    return render(request, "scans.html", scans=items, page=page, pages=pages, total=total,
                  first=(page - 1) * PAGE_SIZE + 1 if items else 0, last=(page - 1) * PAGE_SIZE + len(items),
                  active="scans", page_title="Scans")


@router.get("/scans/{scan_id}", response_class=HTMLResponse)
def scan_detail(scan_id: str, request: Request, conn: Conn) -> HTMLResponse:
    scan = get_scan(conn, scan_id)
    doc = scan_document(request, scan)
    analyses = [a for a in doc.get("analyses", []) if isinstance(a, dict)] if isinstance(doc.get("analyses"), list) else []
    unknown = {_text(a.get("symbol"), 20) for a in analyses if a.get("skipped") == "unknown_asset_class"}
    ranking = doc.get("ranking")
    files = {kind: scan_file(request, scan, kind) is not None for kind in ("md", "json")}
    view = {
        "id": scan.id, "created_at": scan.created_at, "top_n": _int(scan.top_n), "degraded": bool(scan.degraded),
        "reasons": reasons_view(scan), "sources": sources_view(scan), "usage": usage_view(scan),
        "rows": rows_view(scan, unknown), "run_id": scan.run_id, "files": files,
        "ranking": _text(ranking, 1200) if isinstance(ranking, str) and ranking.strip() else scan_mod.RANKING_FORMULA,
        "ranking_current": not (isinstance(ranking, str) and ranking.strip()),
        "analyses": [{"symbol": _text(a.get("symbol"), 20), "status": _text(a.get("status"), 30),
                      "skipped": _text(a.get("skipped"), 40).replace("_", " ") or None} for a in analyses],
    }
    return render(request, "scan.html", scan=view, active="scans", page_title=f"Scan #{scan.id}")


@router.get("/scans/{scan_id}/file/{kind}")
def scan_file_download(scan_id: str, kind: str, request: Request, conn: Conn) -> PlainTextResponse:
    scan = get_scan(conn, scan_id)
    path = scan_file(request, scan, kind) if kind in ("md", "json") else None
    if path is None:
        raise HTTPException(404)
    return PlainTextResponse(path.read_text(encoding="utf-8", errors="replace"),
                             headers={"Content-Disposition": "inline", "Cache-Control": "no-store"})
