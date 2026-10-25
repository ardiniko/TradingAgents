"""Shadow A/B for the final call (T5.3).

With ``config["fork"]["shadow"]["portfolio_manager"] = "provider:model[:effort]"`` (or the env
``TRADINGAGENTS_SHADOW_PORTFOLIO_MANAGER``) the recorder re-runs ONLY the Portfolio Manager
step on that alternate provider after the real run, with the identical final state the real
PM consumed. The answer is stored as a second ``decisions`` row with ``shadow=1`` (same
run / ticker / trade date / inputs hash); its usage lands in ``role_calls`` under the role
``portfolio_manager_shadow``. Shadow rows never count in the main stats.

Off by default: no spec, no extra call, no behaviour change. A shadow failure never fails the
run and never touches the main decision; it is logged with a fixed category only (MISTAKES #19).
"""

from __future__ import annotations

import logging
import os
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .roles import RoleSpec

logger = logging.getLogger(__name__)

ENV_SHADOW_PM = "TRADINGAGENTS_SHADOW_PORTFOLIO_MANAGER"
ROLE = "portfolio_manager"
SHADOW_ROLE = "portfolio_manager_shadow"


@dataclass(frozen=True)
class ShadowResult:
    rating: str
    thesis: str | None
    decision: str
    spec: RoleSpec
    usage: dict | None


def _category(exc: BaseException) -> str:
    if isinstance(exc, sqlite3.Error):
        return "db_error"
    if isinstance(exc, ValueError):
        return "shadow_spec_invalid"
    if isinstance(exc, OSError):
        return "io_error"
    return "shadow_error"


def shadow_spec(config: Mapping, environ: Mapping[str, str] | None = None) -> RoleSpec | None:
    """The shadow PM's spec, or None when off. Env wins over config. ValueError when malformed
    or the provider is not in the registry. Any fallback chain is dropped: a shadow never
    silently becomes another provider."""
    from .config import _parse_value
    from .providers import registry

    environ = os.environ if environ is None else environ
    raw: Any = str(environ.get(ENV_SHADOW_PM, "")).strip() or None
    if raw is None:
        fork = config.get("fork")
        shadow = fork.get("shadow") if isinstance(fork, Mapping) else None
        raw = shadow.get(ROLE) if isinstance(shadow, Mapping) else None
        if isinstance(raw, str):
            raw = raw.strip() or None
    if not raw:
        return None
    parsed = _parse_value(raw, "shadow portfolio_manager")
    if not registry.is_registered(parsed.provider):
        raise ValueError(f"shadow portfolio_manager: unknown provider '{parsed.provider}'")
    return RoleSpec(parsed.provider, parsed.model, parsed.effort)


def _shadow_llm(config: Mapping, spec: RoleSpec, environ: Mapping[str, str], cache: dict):
    """A role LLM for the PM with ``spec`` as its only slot, built through the fork registry."""
    from .roles import llm_for

    fork = dict(config.get("fork") or {})
    fork["roles"] = {**dict(fork.get("roles") or {}), ROLE: spec}
    env = {k: v for k, v in environ.items() if k.upper() != "TRADINGAGENTS_ROLE_PORTFOLIO_MANAGER"}
    return llm_for(ROLE, default_llm=None, config={**config, "fork": fork}, cache=cache, environ=env)


def run_shadow_pm(config: Mapping, final_state: Mapping, spec: RoleSpec,
                  environ: Mapping[str, str] | None = None, *, cache: dict | None = None) -> ShadowResult:
    """Re-run the PM node on ``spec`` with ``final_state`` (the very state the real PM read).

    ``cache`` collects the shadow's usage; the module-level active usage recorder of the real
    run is restored afterwards. Raises on provider errors (the caller classifies).
    """
    from tradingagents.agents.managers.portfolio_manager import create_portfolio_manager
    from tradingagents.agents.rating import run_rating

    from . import usage as fork_usage
    from .recorder import thesis_from

    environ = os.environ if environ is None else environ
    cache = {} if cache is None else cache
    previous = fork_usage._ACTIVE
    try:
        node = create_portfolio_manager(_shadow_llm(config, spec, environ, cache))
        update = node(dict(final_state))
    finally:
        fork_usage.set_active(previous)
    decision = str(update.get("final_trade_decision") or "")
    if not decision.strip():
        raise RuntimeError("shadow portfolio manager returned no decision")
    rating = run_rating({"final_rating": update.get("final_rating"), "final_trade_decision": decision})
    return ShadowResult(rating=rating, thesis=thesis_from(decision), decision=decision, spec=spec,
                        usage=_shadow_usage(cache, final_state))


def _shadow_usage(cache: dict, final_state: Mapping) -> dict | None:
    from .usage import USAGE_KEY

    recorder = cache.get(USAGE_KEY)
    if recorder is None:
        return None
    data = recorder.snapshot()
    roles = {SHADOW_ROLE if name == ROLE else name: entry for name, entry in data["roles"].items()}
    return {**data, "roles": roles} if roles else None


def _main_decided_at(conn, run_id: int, ticker: str, trade_date: str) -> str | None:
    """``decided_at`` of the newest non-shadow decision of this run/ticker/trade date, if any."""
    row = conn.execute(
        "SELECT decided_at FROM decisions WHERE run_id = ? AND ticker = ? AND trade_date = ? AND shadow = 0 "
        "ORDER BY id DESC LIMIT 1", (run_id, ticker, str(trade_date))).fetchone()
    return row[0] if row else None


def record_shadow(conn, store, *, config: Mapping, environ: Mapping[str, str], run_id: int, ticker: str,
                  trade_date: str, final_state: Mapping, inputs_hash: str | None, asset_class: str | None,
                  report_path: str | None, degraded_flags: list[str],
                  decided_at: str | None = None) -> int | None:
    """Run the shadow PM and write its ``shadow=1`` decision row; returns its id, else None.

    The shadow row carries the main decision's ``decided_at`` (passed in, else read from the main
    row of the same run/ticker/trade date) so a main/shadow pair always shares one scoring entry.
    No-op when the shadow is off. Never raises.
    """
    try:
        spec = shadow_spec(config, environ)
    except Exception as exc:  # noqa: BLE001 - a bad shadow spec never fails the run
        logger.warning("shadow portfolio manager skipped (%s)", _category(exc))
        return None
    if spec is None:
        return None
    cache: dict = {}
    result = None
    decision_id = None
    try:
        result = run_shadow_pm(config, final_state, spec, environ, cache=cache)
        decided_at = decided_at or _main_decided_at(conn, run_id, ticker, trade_date)
        decision_id = store.add_decision(
            conn, run_id=run_id, ticker=ticker, trade_date=trade_date, rating=result.rating,
            thesis=result.thesis, asset_class=asset_class, report_path=report_path, inputs_hash=inputs_hash,
            degraded_flags=degraded_flags, shadow=True, decided_at=decided_at,
            role_map={ROLE: {"provider": spec.provider, "model": spec.model, "effort": spec.effort,
                             "fallback": []}})
    except Exception as exc:  # noqa: BLE001
        logger.warning("shadow portfolio manager failed (%s)", _category(exc))
    try:
        usage = result.usage if result else _shadow_usage(cache, final_state)
        if usage:
            store.add_role_calls(conn, run_id, usage, decision_id=decision_id, ticker=ticker,
                                 efforts={SHADOW_ROLE: spec.effort} if spec.effort else None)
    except Exception as exc:  # noqa: BLE001
        logger.warning("shadow usage not recorded (%s)", _category(exc))
    return decision_id
