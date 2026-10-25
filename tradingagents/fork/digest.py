"""The daily digest: ``<fork home>/digests/YYYY-MM-DD.{md,html}`` plus a ``digests`` row (T3.5).

Contents: per ticker the rating, one-line thesis, change against the previous decision,
degraded flags and run time; the scan's top 5; a health summary; per-provider calls, tokens
and time from this run's ``role_calls``.

Thesis, flags and scan narratives are model/third-party text, so they are untrusted: the HTML
is rendered by Jinja2 with autoescape on (inline CSS, no scripts, no external references) and
the markdown goes through ``scan.md_escape``. The rating class comes from a fixed map, never
from the text itself.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from jinja2 import Environment

from tradingagents.fork import store
from tradingagents.fork.paths import fork_home
from tradingagents.fork.scan import clean_text, md_escape

TOP_N = 5
THESIS_SHOWN = 280

_RATING_CLASS = {
    "buy": "pos", "overweight": "pos", "hold": "mid", "underweight": "neg", "sell": "neg",
}

_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Daily digest {{ d.day }}</title>
<style>
:root{color-scheme:dark;--bg:#0b0e11;--panel:#12171d;--line:#222a33;--fg:#d6dde5;--dim:#7d8996;
--pos:#2ecc8f;--mid:#e0a526;--neg:#f0616d;--na:#7d8996}
*{box-sizing:border-box}
body{margin:0;padding:24px 16px;background:var(--bg);color:var(--fg);
font:14px/1.5 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
main{max-width:1100px;margin:0 auto}
h1{font-size:18px;margin:0 0 4px}h2{font-size:13px;letter-spacing:.08em;text-transform:uppercase;
color:var(--dim);margin:28px 0 8px}
.sub{color:var(--dim)}
table{width:100%;border-collapse:collapse;background:var(--panel);border:1px solid var(--line)}
th,td{text-align:left;padding:6px 10px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--dim);font-weight:normal;font-size:12px}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
.badge{display:inline-block;padding:1px 8px;border-radius:3px;border:1px solid currentColor;font-size:12px}
.pos{color:var(--pos)}.mid{color:var(--mid)}.neg{color:var(--neg)}.na{color:var(--na)}
.flag{color:var(--mid);font-size:12px}
.status-ok{color:var(--pos)}.status-degraded{color:var(--mid)}.status-failed,.status-timeout{color:var(--neg)}
@media (max-width:700px){th,td{padding:5px 6px}}
</style></head><body><main>
<h1>Daily digest {{ d.day }}</h1>
<div class="sub">Run status <span class="status-{{ d.status_class }}">{{ d.status }}</span>
 &middot; profile {{ d.profile }} &middot; {{ d.tickers|length }} analys{{ 'is' if d.tickers|length == 1 else 'es' }}</div>

<h2>Decisions</h2>
<table><thead><tr><th>Ticker</th><th>Rating</th><th>Thesis</th><th>Change</th><th>Flags</th><th class="num">Time</th></tr></thead><tbody>
{% for t in d.tickers %}<tr>
<td>{{ t.symbol }}{% if t.source == 'scan' %} <span class="sub">(scan)</span>{% endif %}</td>
<td>{% if t.rating %}<span class="badge {{ t.rating_class }}">{{ t.rating }}</span>{% else %}<span class="badge status-{{ t.status_class }}">{{ t.status }}</span>{% endif %}</td>
<td>{{ t.thesis or '' }}</td>
<td>{{ t.change }}</td>
<td>{% for f in t.flags %}<span class="flag">{{ f }}</span> {% endfor %}</td>
<td class="num">{{ t.time }}</td></tr>
{% else %}<tr><td colspan="6" class="sub">No analyses ran.</td></tr>{% endfor %}
</tbody></table>

<h2>Scan top {{ d.scan_rows|length }}</h2>
{% if d.scan_rows %}<table><thead><tr><th class="num">#</th><th>Symbol</th><th>Sources</th><th class="num">Score</th><th>Narrative</th></tr></thead><tbody>
{% for r in d.scan_rows %}<tr><td class="num">{{ r.position }}</td><td>{{ r.symbol }}</td><td>{{ r.sources }}</td><td class="num">{{ r.score }}</td><td>{{ r.narrative }}</td></tr>
{% endfor %}</tbody></table>{% else %}<div class="sub">{{ d.scan_note }}</div>{% endif %}

<h2>Health</h2>
<table><tbody>
{% for line in d.health %}<tr><td>{{ line.label }}</td><td class="{{ line.cls }}">{{ line.value }}</td></tr>
{% endfor %}</tbody></table>

<h2>Providers (this run)</h2>
{% if d.providers %}<table><thead><tr><th>Provider</th><th class="num">Calls</th><th class="num">Failures</th><th class="num">Tokens in</th><th class="num">Tokens out</th><th class="num">Time</th></tr></thead><tbody>
{% for p in d.providers %}<tr><td>{{ p.provider }}</td><td class="num">{{ p.calls }}</td><td class="num">{{ p.failures }}</td><td class="num">{{ p.input_tokens }}</td><td class="num">{{ p.output_tokens }}</td><td class="num">{{ p.time }}</td></tr>
{% endfor %}</tbody></table>{% else %}<div class="sub">No provider calls recorded.</div>{% endif %}
</main></body></html>
"""

_env = Environment(autoescape=True)   # every {{ }} is HTML-escaped
_template = _env.from_string(_HTML)


# --- data shaping --------------------------------------------------------------------------

def fmt_ms(ms: int | float | None) -> str:
    if not ms:
        return "-"
    seconds = int(round(ms / 1000))
    return f"{seconds // 60}m{seconds % 60:02d}s" if seconds >= 60 else f"{seconds}s"


def _status_class(status: str) -> str:
    return status if status in ("ok", "degraded", "failed", "timeout") else "failed"


def _rating_class(rating: str | None) -> str:
    return _RATING_CLASS.get(str(rating or "").strip().lower(), "na")


def _change(conn: sqlite3.Connection | None, decision_id: int | None, ticker: str) -> str:
    """Rating change against the previous (earlier, non-shadow) decision of this ticker."""
    if conn is None or decision_id is None:
        return "-"
    history = [d for d in store.ticker_history(conn, ticker) if not d.shadow]
    ids = [d.id for d in history]
    if decision_id not in ids:
        return "-"
    later = history[ids.index(decision_id) + 1:]   # newest first, so older ones follow
    if not later:
        return "first decision"
    prev, current = later[0].rating, history[ids.index(decision_id)].rating
    return "unchanged" if prev == current else f"{prev} -> {current}"


def ticker_rows(conn: sqlite3.Connection | None, outcomes: Sequence[Mapping[str, Any]]) -> list[dict]:
    decisions: dict[int, Any] = {}
    if conn is not None:
        for out in outcomes:
            did = out.get("decision_id")
            if did is not None:
                row = conn.execute("SELECT * FROM decisions WHERE id = ?", (did,)).fetchone()
                if row is not None:
                    decisions[did] = store.Decision.from_row(row)
    rows = []
    for out in outcomes:
        decision = decisions.get(out.get("decision_id"))
        status = str(out.get("status") or "failed")
        flags = [clean_text(f, 60) for f in (decision.degraded_flags if decision else out.get("flags") or [])]
        if status in ("failed", "timeout") and out.get("reason"):
            flags.append(clean_text(out["reason"], 60))
        rows.append({
            "symbol": clean_text(out.get("symbol"), 20),
            "source": out.get("source", "watchlist"),
            "status": status,
            "status_class": _status_class(status),
            "rating": clean_text(decision.rating, 30) if decision else None,
            "rating_class": _rating_class(decision.rating if decision else None),
            "thesis": clean_text(decision.thesis, THESIS_SHOWN) if decision and decision.thesis else "",
            "change": _change(conn, decision.id if decision else None, str(out.get("symbol"))),
            "flags": flags,
            "time": fmt_ms(out.get("wall_ms")),
        })
    return rows


def provider_rows(conn: sqlite3.Connection | None, run_id: int | None) -> list[dict]:
    if conn is None or run_id is None:
        return []
    agg: dict[str, dict[str, int]] = {}
    detail = store.run_detail(conn, run_id)
    for call in detail.role_calls if detail else []:
        row = agg.setdefault(call.provider or "unknown",
                             {"calls": 0, "failures": 0, "input_tokens": 0, "output_tokens": 0, "wall_ms": 0})
        row["calls"] += call.calls
        row["failures"] += call.failures
        row["input_tokens"] += call.input_tokens
        row["output_tokens"] += call.output_tokens
        row["wall_ms"] += call.wall_ms
    return [
        {"provider": clean_text(name, 40), **vals, "time": fmt_ms(vals["wall_ms"])}
        for name, vals in sorted(agg.items())
    ]


def scan_rows(scan: Mapping | None) -> list[dict]:
    rows = []
    for row in ((scan or {}).get("rows") or [])[:TOP_N]:
        rows.append({
            "position": row.get("position", len(rows) + 1),
            "symbol": clean_text(row.get("symbol"), 20),
            "sources": clean_text(", ".join(str(s) for s in row.get("sources") or []), 60),
            "score": f"{float(row.get('score') or 0):.3f}",
            "narrative": clean_text(row.get("narrative"), 140),
        })
    return rows


def health_lines(health: Any) -> list[dict]:
    """Label/value rows from a ``health.HealthSnapshot`` (or none)."""
    if health is None:
        return [{"label": "Health", "value": "not checked", "cls": "na"}]
    lines = [{"label": "Overall", "value": "ok" if health.overall_ok else "attention needed",
              "cls": "pos" if health.overall_ok else "neg"}]
    for name, sub in sorted(health.subscriptions.items()):
        value = "ok" if sub.ok else (sub.error_category or "problem")
        if sub.expires_at:
            value += f" (expires {sub.expires_at[:10]})"
        lines.append({"label": clean_text(name, 30), "value": clean_text(value, 80),
                      "cls": "pos" if sub.ok else "neg"})
    if health.grok_expires_soon:
        lines.append({"label": "Grok", "value": "subscription expires within 48h", "cls": "mid"})
    for warning in health.warnings:
        lines.append({"label": "Warning", "value": clean_text(warning.get("category"), 60), "cls": "mid"})
    if health.error_category:
        lines.append({"label": "Check error", "value": clean_text(health.error_category, 60), "cls": "neg"})
    return lines


def build(conn: sqlite3.Connection | None, *, day: str, run_id: int | None, status: str, profile: str,
          outcomes: Sequence[Mapping[str, Any]], scan: Mapping | None, health: Any,
          scan_note: str = "No scan in this run.") -> dict:
    tickers = ticker_rows(conn, outcomes)
    return {
        "day": clean_text(day, 10), "status": status, "status_class": _status_class(status),
        "profile": clean_text(profile, 20), "tickers": tickers, "scan_rows": scan_rows(scan),
        "scan_note": scan_note, "health": health_lines(health),
        "providers": provider_rows(conn, run_id),
    }


# --- rendering -----------------------------------------------------------------------------

def render_html(data: Mapping[str, Any]) -> str:
    return _template.render(d=dict(data))


def render_markdown(data: Mapping[str, Any]) -> str:
    lines = [f"# Daily digest {md_escape(data['day'])}", "",
             f"Run status **{md_escape(data['status'])}** · profile {md_escape(data['profile'])}", "",
             "## Decisions", "",
             "| Ticker | Rating | Thesis | Change | Flags | Time |",
             "|--------|--------|--------|--------|-------|-----:|"]
    for t in data["tickers"]:
        lines.append("| {sym} | {rating} | {thesis} | {change} | {flags} | {time} |".format(
            sym=md_escape(t["symbol"]), rating=md_escape(t["rating"] or t["status"]),
            thesis=md_escape(t["thesis"]), change=md_escape(t["change"]),
            flags=md_escape(", ".join(t["flags"])), time=md_escape(t["time"])))
    if not data["tickers"]:
        lines.append("| No analyses ran. | | | | | |")
    lines += ["", f"## Scan top {len(data['scan_rows'])}", ""]
    if data["scan_rows"]:
        lines += ["| # | Symbol | Sources | Score | Narrative |", "|--:|--------|---------|------:|-----------|"]
        lines += [f"| {r['position']} | {md_escape(r['symbol'])} | {md_escape(r['sources'])} | {r['score']} | "
                  f"{md_escape(r['narrative'])} |" for r in data["scan_rows"]]
    else:
        lines.append(md_escape(data["scan_note"]))
    lines += ["", "## Health", ""]
    lines += [f"- {md_escape(h['label'])}: {md_escape(h['value'])}" for h in data["health"]]
    lines += ["", "## Providers (this run)", ""]
    if data["providers"]:
        lines += ["| Provider | Calls | Failures | Tokens in | Tokens out | Time |",
                  "|----------|------:|---------:|----------:|-----------:|-----:|"]
        lines += [f"| {md_escape(p['provider'])} | {p['calls']} | {p['failures']} | {p['input_tokens']} | "
                  f"{p['output_tokens']} | {p['time']} |" for p in data["providers"]]
    else:
        lines.append("No provider calls recorded.")
    return "\n".join(lines) + "\n"


def digests_dir(home: Path | None = None) -> Path:
    return (home or fork_home()) / "digests"


def write_digest(conn: sqlite3.Connection, data: Mapping[str, Any], *, run_id: int | None = None,
                 home: Path | None = None) -> tuple[Path, Path]:
    """Write ``digests/<day>.md`` + ``.html`` and store the ``digests`` row."""
    out = digests_dir(home)
    out.mkdir(parents=True, exist_ok=True)
    md_path, html_path = out / f"{data['day']}.md", out / f"{data['day']}.html"
    md_path.write_text(render_markdown(data), encoding="utf-8")
    html_path.write_text(render_html(data), encoding="utf-8")
    store.add_digest(conn, day=data["day"], md_path=str(md_path), html_path=str(html_path), run_id=run_id)
    return md_path, html_path
