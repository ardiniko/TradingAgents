"""Asset-class detection and what it decides: the analyst set and the benchmark (T2.4, DECISIONS #23).

``classify(symbol)`` returns ``us_equity | us_etf | crypto | non_us_equity``: suffix
heuristics first (no network), then Yahoo's ``quoteType``/``exchange`` when known.
With the fork on, crypto runs the market, sentiment and news analysts (fundamentals
are empty for a coin) and is benchmarked against BTC-USD, so the alpha of BTC-USD
against itself is always 0 (accepted: one benchmark for every coin). With the fork
off every function here is a no-op.
"""

import logging
import os
from collections.abc import Mapping, Sequence
from typing import Any

from tradingagents.dataflows.symbols import crypto_base, normalize_symbol

logger = logging.getLogger(__name__)

US_EQUITY, US_ETF, CRYPTO, NON_US_EQUITY = "us_equity", "us_etf", "crypto", "non_us_equity"
ASSET_CLASSES = (US_EQUITY, US_ETF, CRYPTO, NON_US_EQUITY)
# Not a configurable class: the identity lookup could not resolve the symbol (T2.8).
UNKNOWN = "unknown"

CRYPTO_BENCHMARK = "BTC-USD"
CRYPTO_QUOTES = ("USD", "USDT", "USDC", "EUR", "GBP", "BTC", "ETH")
_CRYPTO_SUFFIXES = tuple(f"-{q}" for q in CRYPTO_QUOTES)

# Yahoo exchange suffixes outside the US (a dotted US class share such as BRK.B is not one).
_NON_US_SUFFIXES = frozenset({
    "L", "DE", "F", "PA", "AS", "MI", "MC", "BR", "LS", "VI", "SW", "ST", "HE", "CO", "OL", "IR", "IC",
    "WA", "PR", "AT", "IS", "TA", "T", "HK", "SS", "SZ", "SH", "KS", "KQ", "TW", "TWO", "SI", "BK", "KL",
    "JK", "NS", "BO", "AX", "NZ", "TO", "V", "NE", "CN", "SA", "MX", "BA", "SN", "JO", "CA", "QA", "SR",
})

_US_EXCHANGES = frozenset({
    "NMS", "NGM", "NCM", "NAS", "NASDAQ", "NYQ", "NYS", "NYSE", "ASE", "AMEX", "PCX", "ARCA", "BTS", "BATS",
    "PNK", "OQB", "OQX", "OTC", "OBB", "NYSEARCA", "NYSEAMERICAN",
})

# Internal analyst keys; the user-facing "sentiment" is the "social" analyst.
_ANALYST_ALIASES = {"sentiment": "social"}
ANALYSTS = ("market", "social", "news", "fundamentals")
DEFAULT_ANALYSTS_BY_CLASS: dict[str, tuple[str, ...]] = {CRYPTO: ("market", "social", "news")}

ENV_FLAG = "TRADINGAGENTS_FORK"
_TRUE = {"1", "true", "yes", "on"}

_cache: dict[str, str] = {}


def clear_cache() -> None:
    _cache.clear()


def _lookup_info(symbol: str) -> dict | None:
    """Yahoo identity fields for ``symbol`` (cached upstream); None when unavailable."""
    from tradingagents.agents.context import resolve_instrument_identity
    identity = resolve_instrument_identity(symbol)
    if not identity:
        return None
    return {"quoteType": identity.get("quote_type"), "exchange": identity.get("exchange")}


def _by_suffix(symbol: str) -> str | None:
    if symbol.endswith(_CRYPTO_SUFFIXES):
        return CRYPTO
    if "." in symbol and symbol.rpartition(".")[2] in _NON_US_SUFFIXES:
        return NON_US_EQUITY
    return None


def _by_info(info: Mapping[str, Any]) -> str | None:
    kind = str(info.get("quoteType") or "").upper()
    exchange = str(info.get("exchange") or "").upper()
    if kind == "CRYPTOCURRENCY":
        return CRYPTO
    if kind == "ETF":
        return US_ETF
    if kind == "EQUITY":
        return NON_US_EQUITY if exchange and exchange not in _US_EXCHANGES else US_EQUITY
    return None


def classify(symbol: str, *, info: Mapping[str, Any] | None = None) -> str:
    """The asset class of ``symbol``.

    Suffix first, then ``info`` (a Yahoo ``{"quoteType", "exchange"}`` mapping; looked up when
    omitted). Answers from a lookup are cached per process. A lookup that cannot resolve the
    symbol gives ``crypto`` for a known bare crypto base, else ``unknown`` (not cached).
    Injected ``info`` is never cached (an empty mapping means ``us_equity``).
    """
    canonical = str(normalize_symbol(symbol) or "").strip().upper()
    by_suffix = _by_suffix(canonical)
    if by_suffix:
        return by_suffix
    if info is not None:
        return _by_info(info) or US_EQUITY
    if canonical in _cache:
        return _cache[canonical]
    try:
        fetched = _lookup_info(canonical)
    except Exception as exc:  # noqa: BLE001 - classification never blocks a run
        logger.debug("asset class lookup failed for %s: %s", canonical, exc)
        fetched = None
    result = _by_info(fetched) if fetched else None
    if result is None:
        # Not resolvable: a bare known crypto base is crypto, anything else is unknown
        # (X-only tickers such as ZEC or HYPE). Not cached: the lookup is asked again.
        return CRYPTO if crypto_base(f"{canonical}-USD") else UNKNOWN
    _cache[canonical] = result
    return result


def _fork_on(config: Mapping[str, Any], environ: Mapping[str, str] | None) -> bool:
    env = os.environ if environ is None else environ
    return bool(config.get("fork")) or str(env.get(ENV_FLAG, "")).strip().lower() in _TRUE


def _canonical_analyst(name: str) -> str:
    key = _ANALYST_ALIASES.get(str(name).strip().lower(), str(name).strip().lower())
    if key not in ANALYSTS:
        raise ValueError(f"config['fork']['analysts_by_asset_class']: unknown analyst '{name}'; "
                         f"choose from market, sentiment, news, fundamentals")
    return key


def _allowed_by_class(config: Mapping[str, Any]) -> dict[str, tuple[str, ...]]:
    allowed = dict(DEFAULT_ANALYSTS_BY_CLASS)
    override = (config.get("fork") or {}).get("analysts_by_asset_class") or {}
    for name, analysts in override.items():
        if name not in ASSET_CLASSES:
            raise ValueError(f"config['fork']['analysts_by_asset_class']: unknown asset class '{name}'; "
                             f"choose from {', '.join(ASSET_CLASSES)}")
        allowed[name] = tuple(_canonical_analyst(a) for a in analysts)
    return allowed


def analysts_for(symbol: str, requested: Sequence[str], config: Mapping[str, Any],
                 environ: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """The analysts to run for ``symbol``: ``requested`` narrowed by its class's set.

    Fork off: ``requested`` unchanged. A class with no set (or one where nothing requested
    survives) keeps ``requested`` / takes the class set respectively.
    """
    requested = tuple(requested)
    if not _fork_on(config, environ):
        return requested
    kind = classify(symbol)
    if kind == UNKNOWN:  # an explicit user run is treated like a US equity
        kind = US_EQUITY
    allowed = _allowed_by_class(config).get(kind)
    if allowed is None:
        return requested
    kept = tuple(a for a in requested if a in allowed)
    dropped = [a for a in requested if a not in allowed]
    if dropped:
        logger.info("%s is %s: skipping the %s analyst(s)", symbol, kind, ", ".join(dropped))
    return kept or tuple(a for a in ANALYSTS if a in allowed)


def with_crypto_benchmark(config: dict, environ: Mapping[str, str] | None = None) -> dict:
    """``config`` with every crypto pair mapped to BTC-USD in ``benchmark_map``.

    Fork off: ``config`` itself. Otherwise a copy (the caller's dict is untouched). An explicit
    ``benchmark_ticker`` still wins, since upstream's ``resolve_benchmark`` checks it first.
    """
    if not _fork_on(config, environ):
        return config
    mapped = {**(config.get("benchmark_map") or {}), **dict.fromkeys(_CRYPTO_SUFFIXES, CRYPTO_BENCHMARK)}
    return {**config, "benchmark_map": mapped}


def prepare_graph(graph: Any, symbol: str) -> None:
    """Fit a built ``TradingAgentsGraph`` to ``symbol``'s class (the one hook in trading_graph.py).

    Rebuilds the workflow only when the class changes the analyst set. Fork off: nothing.
    """
    config = graph.config
    if not _fork_on(config, None):
        return
    analysts = analysts_for(symbol, graph.selected_analysts, config)
    if analysts == tuple(graph.selected_analysts):
        return
    graph.selected_analysts = analysts
    graph.workflow = graph.graph_setup.setup_graph(analysts, memory_node=graph._memory_step)
    graph.graph = graph.workflow.compile()
