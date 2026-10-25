"""``/accuracy``: forward-scoring results (T5.2). Read-only SQL over decisions joined to settlements.

For the chosen horizon (1, 5 or 20 trading days) every settled decision is one row. Main decisions
(``shadow = 0``) feed the headline, the breakdowns by PM provider/model, asset class and rating bucket,
the cumulative excess-return curve and the latest-settlements table. Shadow decisions (T5.3 A/B runs of
the final call on another provider) only ever appear in the A/B section.

Definitions: n counts settled decisions; hit-rate is hits over decisions that have a hit verdict
(Buy/Hold/Sell family only); mean excess and mean return skip NULL values. Groups with n < 20 are
labelled "not significant". Forward scoring only: historical backtests are contaminated (DECISIONS #18).

The PM provider is the one that ANSWERED the ``portfolio_manager`` call, read from ``role_calls`` (a
fallback answer is credited to the fallback provider); decisions without such a row group under "unknown".
The A/B card uses only PAIRS: a main and a shadow decision with the same run, ticker and trade date, both
settled at the horizon. ``pm_label`` (the configured role_map) is kept for reference but no longer groups.
"""

from __future__ import annotations

import json
from collections import defaultdict
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from tradingagents.fork.scoring import BUY, HORIZONS, SELL

from ..app import Conn, rating_tone, render

router = APIRouter()

DEFAULT_HORIZON = 5
MIN_N = 20
LATEST = 20
CURVE_W, CURVE_H, CURVE_PAD = 640, 200, 14


def parse_horizon(raw: str | None) -> int | None:
    if raw is None:
        return DEFAULT_HORIZON
    try:
        value = int(raw.strip())
    except ValueError:
        return None
    return value if value in HORIZONS else None


# --- formatting ---------------------------------------------------------------------------------

def pct(value: float | None, signed: bool = True) -> str:
    if value is None:
        return "n/a"
    shown = round(value * 100, 2 if signed else 1) + 0.0   # + 0.0 turns -0.0 into 0.0
    return f"{shown:+.2f}%" if signed else f"{shown:.1f}%"


def _tone(value: float | None) -> str:
    if value is None or value == 0:
        return "mute"
    return "pos" if value > 0 else "neg"


# --- grouping -----------------------------------------------------------------------------------

def bucket(rating: str | None) -> str:
    key = (rating or "").strip().lower()
    if key in BUY:
        return "Buy / Overweight"
    if key in SELL:
        return "Sell / Underweight"
    if key == "hold":
        return "Hold"
    return "Other"


def pm_label(raw: Any) -> str:
    """'chatgpt:gpt-6.1-sol' from a decision's role_map, or 'unknown'."""
    role_map = raw
    if isinstance(raw, str):
        try:
            role_map = json.loads(raw)
        except ValueError:
            role_map = None
    if not isinstance(role_map, dict):
        return "unknown"
    pm = role_map.get("portfolio_manager")
    if isinstance(pm, dict):
        provider, model = pm.get("provider"), pm.get("model")
        if isinstance(provider, str) and provider.strip():
            label = provider.strip()
            return f"{label}:{model.strip()}" if isinstance(model, str) and model.strip() else label
        return "unknown"
    if isinstance(pm, str) and pm.strip():
        return pm.strip()
    return "unknown"


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value == value and abs(value) != float("inf") else None


def summarise(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    judged = [r for r in rows if r["hit"] is not None]
    hits = sum(1 for r in judged if r["hit"])
    excess = [r["excess"] for r in rows if r["excess"] is not None]
    rets = [r["ret"] for r in rows if r["ret"] is not None]
    bench = [r["bench_ret"] for r in rows if r["bench_ret"] is not None]
    mean = lambda xs: sum(xs) / len(xs) if xs else None   # noqa: E731
    out = {"n": n, "judged": len(judged), "hits": hits,
           "hit_rate": hits / len(judged) if judged else None,
           "mean_excess": mean(excess), "mean_ret": mean(rets), "mean_bench": mean(bench)}
    out["weak"] = n < MIN_N
    return out


def _decorate(label: str, rows: list[dict[str, Any]], scale: float, **extra: Any) -> dict[str, Any]:
    s = summarise(rows)
    me = s["mean_excess"]
    s.update(label=label, hit_text=pct(s["hit_rate"], signed=False), excess_text=pct(me),
             excess_tone=_tone(me), hit_pct=round((s["hit_rate"] or 0) * 100, 1),
             excess_w=round(min(abs(me or 0) / scale, 1) * 50, 1), excess_neg=(me or 0) < 0,
             hit_known=s["hit_rate"] is not None, **extra)
    return s


def build_groups(rows: list[dict[str, Any]], key, order: list[str] | None = None) -> list[dict[str, Any]]:
    bucketed: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        bucketed[key(row)].append(row)
    scale = max((abs(summarise(v)["mean_excess"] or 0) for v in bucketed.values()), default=0) or 0.01
    names = [n for n in (order or []) if n in bucketed] + sorted(n for n in bucketed if n not in (order or []))
    return [_decorate(name, bucketed[name], scale) for name in names]


# --- curve --------------------------------------------------------------------------------------

def curve_view(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Cumulative excess return in decision order, as SVG coordinates computed server-side."""
    ordered = sorted((r for r in rows if r["excess"] is not None), key=lambda r: (r["trade_date"], r["id"]))
    if len(ordered) < 2:
        return None
    cumulative, total = [], 0.0
    for r in ordered:
        total += r["excess"]
        cumulative.append(total)
    low, high = min(0.0, *cumulative), max(0.0, *cumulative)
    span = (high - low) or 1.0
    inner_w, inner_h = CURVE_W - 2 * CURVE_PAD, CURVE_H - 2 * CURVE_PAD

    def y(v: float) -> float:
        return CURVE_PAD + (high - v) / span * inner_h

    step = inner_w / (len(cumulative) - 1)
    points = [(CURVE_PAD + i * step, y(v)) for i, v in enumerate(cumulative)]
    line = " ".join(f"{px:.1f},{py:.1f}" for px, py in points)
    zero = y(0.0)
    area = f"{points[0][0]:.1f},{zero:.1f} {line} {points[-1][0]:.1f},{zero:.1f}"
    return {"w": CURVE_W, "h": CURVE_H, "line": line, "area": area, "zero": round(zero, 1),
            "x0": CURVE_PAD, "x1": CURVE_W - CURVE_PAD, "last_x": round(points[-1][0], 1),
            "last_y": round(points[-1][1], 1), "final": pct(total), "tone": _tone(total), "n": len(cumulative),
            "first_date": ordered[0]["trade_date"], "last_date": ordered[-1]["trade_date"],
            "peak": pct(max(cumulative)), "trough": pct(min(cumulative))}


# --- view ---------------------------------------------------------------------------------------

def answered_by(conn: Any):
    """A lookup ``(decision_id, run_id, ticker, shadow) -> 'provider:model'`` of who ANSWERED the PM call.

    Read from ``role_calls`` (not the configured role_map): the decision's own rows, else the run+ticker rows
    that carry no decision id. A row answered when its calls did not all fail, so a fallback answer is credited
    to the fallback provider. Shadow PM calls live under the role ``portfolio_manager_shadow``.
    """
    by_decision: dict[int, list[Any]] = defaultdict(list)
    by_run: dict[tuple[int, str], list[Any]] = defaultdict(list)
    for r in conn.execute("SELECT run_id, decision_id, ticker, role, provider, model, calls, failures FROM role_calls "
                          "WHERE role IN ('portfolio_manager', 'portfolio_manager_shadow') AND calls > 0 "
                          "AND provider IS NOT NULL ORDER BY id"):
        if r["decision_id"] is not None:
            by_decision[r["decision_id"]].append(r)
        elif r["ticker"]:
            by_run[(r["run_id"], r["ticker"])].append(r)

    def label(rows: list[Any], shadow: bool) -> str | None:
        role = "portfolio_manager_shadow" if shadow else "portfolio_manager"
        mine = [r for r in rows if r["role"] == role]
        pick = [r for r in mine if r["calls"] > r["failures"]] or mine
        if not pick:
            return None
        r = pick[-1]
        model = (r["model"] or "").strip()
        return f"{r['provider']}:{model}" if model else str(r["provider"])

    def lookup(decision_id: int, run_id: int, ticker: str, shadow: bool) -> str:
        rows = by_decision.get(decision_id)
        if rows is None:
            rows = by_run.get((run_id, ticker), [])
        return label(rows, shadow) or "unknown"

    return lookup


def load_rows(conn: Any, horizon: int) -> list[dict[str, Any]]:
    answered = answered_by(conn)
    out = []
    for r in conn.execute(
        "SELECT s.id AS sid, s.decision_id, s.horizon_days, s.settled_at, s.ret, s.bench_ticker, s.bench_ret, "
        "s.excess, s.hit, d.id AS id, d.run_id, d.ticker, d.asset_class, d.trade_date, d.rating, d.shadow, "
        "d.role_map FROM settlements s JOIN decisions d ON d.id = s.decision_id WHERE s.horizon_days = ? "
        "ORDER BY d.trade_date, d.id", (horizon,)):
        out.append({"sid": r["sid"], "id": r["id"], "run_id": r["run_id"], "ticker": r["ticker"],
                    "asset_class": (r["asset_class"] or "").strip() or "unknown", "trade_date": r["trade_date"],
                    "rating": r["rating"], "shadow": bool(r["shadow"]), "settled_at": r["settled_at"],
                    "ret": _num(r["ret"]), "bench_ret": _num(r["bench_ret"]), "excess": _num(r["excess"]),
                    "bench_ticker": r["bench_ticker"], "hit": None if r["hit"] is None else bool(r["hit"]),
                    "pm": answered(r["id"], r["run_id"], r["ticker"], bool(r["shadow"]))})
    return out


def pair_rows(main: list[dict[str, Any]], shadow: list[dict[str, Any]]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """(main, shadow) pairs with the same run, ticker and trade date; unpaired rows are dropped."""
    shadows: dict[tuple[Any, str, str], dict[str, Any]] = {}
    for r in shadow:
        shadows.setdefault((r["run_id"], r["ticker"], r["trade_date"]), r)
    seen: set[tuple[Any, str, str]] = set()
    pairs = []
    for m in main:
        key = (m["run_id"], m["ticker"], m["trade_date"])
        if key in shadows and key not in seen:
            seen.add(key)
            pairs.append((m, shadows[key]))
    return pairs


def ab_view(main: list[dict[str, Any]], shadow: list[dict[str, Any]]) -> dict[str, Any]:
    """The paired A/B card: n pairs, hit-rate each side, mean excess difference, rating-bucket agreement."""
    pairs = pair_rows(main, shadow)
    n = len(pairs)
    ms, ss = summarise([m for m, _ in pairs]), summarise([s for _, s in pairs])
    diffs = [m["excess"] - s["excess"] for m, s in pairs if m["excess"] is not None and s["excess"] is not None]
    diff = sum(diffs) / len(diffs) if diffs else None
    agree = sum(1 for m, s in pairs if bucket(m["rating"]) == bucket(s["rating"]))
    rate = agree / n if n else None
    return {"n": n, "weak": n < MIN_N, "main_hit": pct(ms["hit_rate"], signed=False),
            "shadow_hit": pct(ss["hit_rate"], signed=False), "diff": diff, "diff_text": pct(diff),
            "diff_tone": _tone(diff), "agree": agree, "agree_rate": rate, "agree_text": pct(rate, signed=False)}


def accuracy_view(conn: Any, horizon: int) -> dict[str, Any]:
    rows = load_rows(conn, horizon)
    main = [r for r in rows if not r["shadow"]]
    shadow = [r for r in rows if r["shadow"]]
    head = summarise(main)
    ab = ab_view(main, shadow)
    latest = sorted(main, key=lambda r: (r["settled_at"] or "", r["sid"]), reverse=True)[:LATEST]
    return {
        "horizon": horizon, "any": bool(rows), "any_main": bool(main), "n_shadow": len(shadow),
        "head": {**head, "hit_text": pct(head["hit_rate"], signed=False), "excess_text": pct(head["mean_excess"]),
                 "ret_text": pct(head["mean_ret"]), "bench_text": pct(head["mean_bench"]),
                 "excess_tone": _tone(head["mean_excess"]),
                 "hit_tone": "mute" if head["hit_rate"] is None else "pos" if head["hit_rate"] >= 0.5 else "neg"},
        "by_pm": build_groups(main, lambda r: r["pm"]),
        "by_class": build_groups(main, lambda r: r["asset_class"]),
        "by_rating": build_groups(main, lambda r: bucket(r["rating"]),
                                  ["Buy / Overweight", "Hold", "Sell / Underweight", "Other"]),
        "ab": ab, "curve": curve_view(main),
        "latest": [{**r, "tone": rating_tone(r["rating"]), "ret_text": pct(r["ret"]), "bench_text": pct(r["bench_ret"]),
                    "excess_text": pct(r["excess"]), "excess_tone": _tone(r["excess"]),
                    "verdict": "n/a" if r["hit"] is None else "hit" if r["hit"] else "miss"} for r in latest],
    }


@router.get("/accuracy", response_class=HTMLResponse)
def accuracy_page(request: Request, conn: Conn, horizon: str | None = None) -> HTMLResponse:
    chosen = parse_horizon(horizon)
    if chosen is None:
        return render(request, "error.html", status_code=422, code=422, title="Invalid horizon",
                      detail=f"horizon must be one of {', '.join(str(h) for h in HORIZONS)} (trading days).")
    return render(request, "accuracy.html", active="accuracy", page_title="Accuracy",
                  a=accuracy_view(conn, chosen), horizons=HORIZONS, min_n=MIN_N)
