"""Report viewer (T4.3): saved report folders, a decision's report, and a guarded file route.

Where reports live (confirmed in ``tradingagents/reporting.py`` and ``graph/trading_graph.py``):

* ``<results>/reports/<TICKER>_<YYYYMMDD_HHMMSS>/`` (local time) is the saved report tree: section
  files in ``1_analysts/ .. 5_portfolio/`` plus ``complete_report.md`` and ``complete_report.html``.
* ``<results>/<TICKER>/<date>/`` is the run dir the decision row points at (``decisions.report_path``).
  It holds ``fork_usage.json``; the state log lives there or in ``<results>/<TICKER>/TradingAgentsStrategy_logs/``
  as ``full_states_log_<date>.json``.

A decision's report is the newest ``reports/<TICKER>_*`` dir stamped at or after ``decided_at`` and within
six hours of it; with none, the run's state log is rendered instead.

Security: report text is untrusted model output. Markdown renders with raw HTML off, images turned into
their alt text and ``rel="noopener noreferrer"`` on links, and the result only reaches the page as
``Markup`` produced by that renderer. ``/reports/file`` serves only whitelisted types from inside the
results dir and answers every rejected path with the same 404.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from markdown_it import MarkdownIt
from markdown_it.common.utils import escapeHtml
from markupsafe import Markup

from tradingagents.fork.dashboard.app import Conn, parse_time, rating_tone, render
from tradingagents.fork.store.models import Decision

router = APIRouter()

PAGE_SIZE = 25
WINDOW = timedelta(hours=6)
MAX_TEXT_BYTES = 1_500_000
FILE_CSP = ("default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; "
            "script-src 'none'; sandbox")
FILE_TYPES = {".html": "text/html; charset=utf-8", ".md": "text/plain; charset=utf-8",
              ".json": "application/json", ".txt": "text/plain; charset=utf-8", ".png": "image/png"}
_DIR_RE = re.compile(r"^(?P<ticker>[A-Za-z0-9][A-Za-z0-9._^=-]*)_(?P<stamp>\d{8}_\d{6})$")
_TICKER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._^=-]{0,31}$")
LOGS_DIR = "TradingAgentsStrategy_logs"

# (group, [(id, label, folder, file, state-log path, open by default)]) in pipeline order.
GROUPS = (
    ("Analyst team", (
        ("market", "Market analyst", "1_analysts", "market.md", ("market_report",), True),
        ("sentiment", "Sentiment analyst", "1_analysts", "sentiment.md", ("sentiment_report",), True),
        ("news", "News analyst", "1_analysts", "news.md", ("news_report",), True),
        ("fundamentals", "Fundamentals analyst", "1_analysts", "fundamentals.md", ("fundamentals_report",), True),
    )),
    ("Research debate", (
        ("bull", "Bull researcher", "2_research", "bull.md", ("investment_debate_state", "bull_history"), False),
        ("bear", "Bear researcher", "2_research", "bear.md", ("investment_debate_state", "bear_history"), False),
        ("manager", "Research manager", "2_research", "manager.md", ("investment_plan",), True),
    )),
    ("Trading desk", (
        ("trader", "Trader", "3_trading", "trader.md", ("trader_investment_plan",), True),
    )),
    ("Risk debate", (
        ("aggressive", "Aggressive analyst", "4_risk", "aggressive.md", ("risk_debate_state", "aggressive_history"), False),
        ("conservative", "Conservative analyst", "4_risk", "conservative.md", ("risk_debate_state", "conservative_history"), False),
        ("neutral", "Neutral analyst", "4_risk", "neutral.md", ("risk_debate_state", "neutral_history"), False),
    )),
    ("Final call", (
        ("decision", "Portfolio manager", "5_portfolio", "decision.md", ("final_trade_decision",), True),
    )),
)


# --- markdown ------------------------------------------------------------------------------------

def _build_markdown() -> MarkdownIt:
    md = MarkdownIt("commonmark", {"html": False, "linkify": False, "typographer": False}).enable("table")
    renderer = md.renderer

    def image(tokens, idx, options, env):   # never fetch anything: show the alt text
        return escapeHtml(tokens[idx].content)

    def link_open(tokens, idx, options, env):
        tokens[idx].attrSet("rel", "noopener noreferrer")
        return renderer.renderToken(tokens, idx, options, env)

    def cell_open(tokens, idx, options, env):   # CSP (style-src 'self') forbids style="text-align:..."
        token = tokens[idx]
        style = str(token.attrGet("style") or "")
        if token.attrs and "style" in token.attrs:
            del token.attrs["style"]
        match = re.search(r"text-align:\s*(left|center|right)", style)
        if match:
            token.attrJoin("class", f"ta-{match.group(1)}")
        return renderer.renderToken(tokens, idx, options, env)

    renderer.rules["image"] = image
    renderer.rules["link_open"] = link_open
    renderer.rules["th_open"] = cell_open
    renderer.rules["td_open"] = cell_open
    return md


_MD = _build_markdown()


def render_markdown(text: str) -> Markup:
    """Untrusted markdown to safe HTML: raw HTML is escaped, images and unsafe links neutralised."""
    return Markup(_MD.render(text or ""))  # noqa: S704  (renderer output with html disabled)


# --- the guarded file route ------------------------------------------------------------------------

def safe_results_file(results_dir: Path, relpath: str) -> Path | None:
    """The real file for ``relpath`` if it is a whitelisted type that lives inside ``results_dir``."""
    if not relpath or "\x00" in relpath or "\\" in relpath or relpath.startswith("/"):
        return None
    parts = relpath.split("/")
    if any(part in ("", ".", "..") or part.startswith(".") for part in parts):
        return None
    if Path(relpath).suffix.lower() not in FILE_TYPES:
        return None
    try:
        root = Path(results_dir).resolve(strict=True)
        real = (root / relpath).resolve(strict=True)
    except (OSError, ValueError, RuntimeError):
        return None
    if not real.is_relative_to(root) or not real.is_file() or real.suffix.lower() not in FILE_TYPES:
        return None
    return real


def _file_url(relpath: str) -> str:
    return "/reports/file/" + "/".join(quote(part, safe="") for part in relpath.split("/"))


@router.get("/reports/file/{relpath:path}")
def report_file(request: Request, relpath: str) -> FileResponse:
    real = safe_results_file(request.app.state.results_dir, relpath)
    if real is None:
        raise HTTPException(status_code=404)
    return FileResponse(real, media_type=FILE_TYPES[real.suffix.lower()],
                        headers={"Content-Security-Policy": FILE_CSP})


# --- saved report folders ----------------------------------------------------------------------------

@dataclass(frozen=True)
class SavedReport:
    name: str
    ticker: str
    at: datetime        # aware, UTC
    path: Path


def _reports_root(request: Request) -> Path | None:
    root = Path(request.app.state.results_dir) / "reports"
    return root if root.is_dir() else None


def _inside(path: Path, results_dir: Path) -> bool:
    try:
        return path.resolve().is_relative_to(Path(results_dir).resolve())
    except (OSError, RuntimeError, ValueError):
        return False


def parse_report_dir(entry: Path) -> SavedReport | None:
    match = _DIR_RE.match(entry.name)
    if not match:
        return None
    try:
        local = datetime.strptime(match["stamp"], "%Y%m%d_%H%M%S")
    except ValueError:
        return None
    return SavedReport(entry.name, match["ticker"], local.astimezone().astimezone(UTC), entry)


def saved_reports(request: Request, ticker: str | None = None) -> list[SavedReport]:
    """Saved report folders, newest first (optionally only one ticker's)."""
    root = _reports_root(request)
    if root is None:
        return []
    found = []
    for entry in root.iterdir():
        report = parse_report_dir(entry) if entry.is_dir() and _inside(entry, request.app.state.results_dir) else None
        if report and (ticker is None or report.ticker.upper() == ticker.upper()):
            found.append(report)
    return sorted(found, key=lambda r: (r.at, r.name), reverse=True)


def dir_size(path: Path) -> int:
    total = 0
    for base, _dirs, names in os.walk(path, followlinks=False):
        for name in names:
            try:
                item = os.lstat(os.path.join(base, name))
            except OSError:
                continue
            if not os.path.islink(os.path.join(base, name)):
                total += item.st_size
    return total


def human_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / 1024 / 1024:.1f} MB"


def _floor(moment: datetime) -> datetime:
    return moment.replace(microsecond=0)


def decision_before(conn: Any, report: SavedReport) -> Decision | None:
    """The report's decision: same ticker, ``decided_at`` closest before the report stamp (within 6 h)."""
    top = report.at.strftime("%Y-%m-%dT%H:%M:%S")
    low = (report.at - WINDOW).strftime("%Y-%m-%dT%H:%M:%S")
    row = conn.execute(
        "SELECT * FROM decisions WHERE ticker = ? COLLATE NOCASE AND decided_at <= ? AND decided_at >= ? "
        "ORDER BY decided_at DESC, id DESC LIMIT 1", (report.ticker, top, low)).fetchone()
    return Decision.from_row(row) if row else None


def report_for_decision(request: Request, decision: Decision) -> SavedReport | None:
    """Newest saved report of the decision's ticker stamped in [decided_at, decided_at + 6 h]."""
    decided = parse_time(decision.decided_at)
    if decided is None:
        return None
    start = _floor(decided)
    for report in saved_reports(request, decision.ticker):   # newest first
        if start <= report.at <= start + WINDOW:
            return report
    return None


# --- loading sections ---------------------------------------------------------------------------------

def _read_text(path: Path, results_dir: Path) -> str | None:
    try:
        if not path.is_file() or not _inside(path, results_dir):
            return None
        with path.open("rb") as handle:
            return handle.read(MAX_TEXT_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return None


def sections_from_dir(folder: Path, results_dir: Path) -> dict[str, str]:
    found: dict[str, str] = {}
    for _group, items in GROUPS:
        for sid, _label, sub, filename, _path, _open in items:
            text = _read_text(folder / sub / filename, results_dir)
            if text and text.strip():
                found[sid] = text
    return found


def sections_from_state(state: Any) -> dict[str, str]:
    found: dict[str, str] = {}
    if not isinstance(state, dict):
        return found
    for _group, items in GROUPS:
        for sid, _label, _sub, _file, path, _open in items:
            value: Any = state
            for key in path:
                value = value.get(key) if isinstance(value, dict) else None
            if isinstance(value, str) and value.strip():
                found[sid] = value
    return found


def find_state_log(request: Request, decision: Decision) -> dict | None:
    results = Path(request.app.state.results_dir)
    candidates: list[Path] = []
    run_dir = Path(decision.report_path) if decision.report_path else None
    if run_dir is None and _TICKER_RE.match(decision.ticker) and _TICKER_RE.match(decision.trade_date):
        run_dir = results / decision.ticker / decision.trade_date
    if run_dir is not None and _inside(run_dir, results) and run_dir.is_dir():
        wanted = run_dir / f"full_states_log_{decision.trade_date}.json"
        candidates.append(wanted)
        candidates += sorted(run_dir.glob("full_states_log_*.json"))
        candidates.append(run_dir.parent / LOGS_DIR / f"full_states_log_{decision.trade_date}.json")
    for path in candidates:
        text = _read_text(path, results)
        if text is None:
            continue
        try:
            data = json.loads(text)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return None


def build_view(found: dict[str, str]) -> tuple[list[dict], list[dict]]:
    """(toc groups, sections) for the sections that have text."""
    toc, sections = [], []
    for group, items in GROUPS:
        entries = []
        for sid, label, _sub, _file, _path, is_open in items:
            if sid not in found:
                continue
            entries.append({"id": f"sec-{sid}", "label": label})
            sections.append({"id": f"sec-{sid}", "label": label, "group": group, "open": is_open,
                             "html": render_markdown(found[sid])})
        if entries:
            toc.append({"title": group, "items": entries})
    return toc, sections


def _page_context(*, found: dict[str, str], folder: SavedReport | None, results_dir: Path, **extra: Any) -> dict:
    toc, sections = build_view(found)
    original = None
    if folder is not None:
        links = {}
        for key, filename in (("html", "complete_report.html"), ("md", "complete_report.md")):
            rel = f"reports/{folder.name}/{filename}"
            links[key] = _file_url(rel) if safe_results_file(results_dir, rel) else None
        original = links if any(links.values()) else None
    return {"active": "reports", "toc": toc, "sections": sections, "original": original, "folder": folder, **extra}


def _dir_sections(report: SavedReport, results: Path) -> dict[str, str]:
    """Section texts of a saved report folder; the complete report stands in when it has no section files."""
    found = sections_from_dir(report.path, results)
    if not found:
        text = _read_text(report.path / "complete_report.md", results)
        found = {"decision": text} if text and text.strip() else {}
    return found


def resolve_decision_report(request: Request, decision: Decision) -> tuple[dict[str, str], SavedReport | None, str]:
    """(sections, saved folder, source) for a decision: the saved report first, else its state log."""
    results = Path(request.app.state.results_dir)
    saved = report_for_decision(request, decision)
    found = _dir_sections(saved, results) if saved else {}
    if found:
        return found, saved, "report"
    return sections_from_state(find_state_log(request, decision)), None, "state_log"


def report_resolvable(request: Request, decision: Decision) -> bool:
    """True when ``/decisions/{id}/report`` has something to show (never raises)."""
    try:
        return bool(resolve_decision_report(request, decision)[0])
    except Exception:   # noqa: BLE001 - a link check must not break the page that asks
        return False


def missing_reason(request: Request, decision: Decision) -> str:
    results = Path(request.app.state.results_dir)
    if decision.report_path:
        run_dir = Path(decision.report_path)
        if not _inside(run_dir, results):
            return ("The run saved its files outside this dashboard's results directory "
                    "(the run used a temporary results dir), so they cannot be shown.")
        if not run_dir.is_dir():
            return "The run's results folder no longer exists; it may have been cleaned up."
    return ("No saved report folder or run state log matches this decision. Reports are written only "
            "when report saving is on for the run.")


def _empty(request: Request, header: dict, *, thesis: str | None, reason: str) -> HTMLResponse:
    # The decision exists, so this is a normal page (200), not a 404.
    return render(request, "report.html", page_title="Report", report=header, source=None, toc=[], sections=[],
                  original=None, folder=None, missing={"thesis": thesis, "reason": reason})


# --- pages ------------------------------------------------------------------------------------------------

@router.get("/reports", response_class=HTMLResponse)
def reports_list(request: Request, conn: Conn, page: str = "1") -> HTMLResponse:
    everything = saved_reports(request)
    pages = max(1, -(-len(everything) // PAGE_SIZE))
    number = min(max(int(page) if page.isdigit() else 1, 1), pages)
    rows = []
    for report in everything[(number - 1) * PAGE_SIZE: number * PAGE_SIZE]:
        decision = decision_before(conn, report)
        rows.append({
            "name": report.name, "ticker": report.ticker.upper(), "at": report.at.isoformat(),
            "size": human_size(dir_size(report.path)),
            "decision_id": decision.id if decision else None,
            "rating": decision.rating if decision else None,
        })
    return render(request, "reports.html", active="reports", page_title="Reports", rows=rows, total=len(everything),
                  page=number, pages=pages)


@router.get("/reports/view/{name}", response_class=HTMLResponse)
def report_view(request: Request, name: str) -> HTMLResponse:
    root = _reports_root(request)
    entry = root / name if root and _DIR_RE.match(name) else None
    report = parse_report_dir(entry) if entry and entry.is_dir() and _inside(entry, request.app.state.results_dir) else None
    if report is None:
        raise HTTPException(status_code=404)
    results = Path(request.app.state.results_dir)
    found = _dir_sections(report, results)
    ctx = _page_context(found=found, folder=report, results_dir=results, source="report",
                        report={"ticker": report.ticker.upper(), "rating": None, "tone": "mute",
                                "trade_date": None, "decided_at": None, "decision_id": None, "run_id": None,
                                "saved_at": report.at.isoformat()})
    return render(request, "report.html", page_title=f"{report.ticker.upper()} report", **ctx)


@router.get("/decisions/{decision_id}/report", response_class=HTMLResponse)
def decision_report(request: Request, conn: Conn, decision_id: int) -> HTMLResponse:
    row = conn.execute("SELECT * FROM decisions WHERE id = ?", (decision_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404)
    decision = Decision.from_row(row)
    results = Path(request.app.state.results_dir)
    found, saved, source = resolve_decision_report(request, decision)
    header = {"ticker": decision.ticker.upper(), "rating": decision.rating, "tone": rating_tone(decision.rating),
              "trade_date": decision.trade_date, "decided_at": decision.decided_at,
              "decision_id": decision.id, "run_id": decision.run_id,
              "saved_at": saved.at.isoformat() if saved else None}
    if not found:
        return _empty(request, header, thesis=decision.thesis, reason=missing_reason(request, decision))
    ctx = _page_context(found=found, folder=saved, results_dir=results, source=source, report=header)
    return render(request, "report.html", page_title=f"{header['ticker']} report", **ctx)
