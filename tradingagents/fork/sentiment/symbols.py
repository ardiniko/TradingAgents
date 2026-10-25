"""Symbol mapping for retail sources: Yahoo-style symbols to cashtags and ApeWisdom ids.

Purely syntactic. A symbol with no safe mapping (exchange suffixes such as
``VOD.L``, indices, forex) returns None unless the caller's config overrides map it.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

from tradingagents.dataflows.symbols import crypto_base

_PLAIN = re.compile(r"^[A-Z]{1,5}$")
_CLASS_SHARE = re.compile(r"^([A-Z]{1,5})-([A-Z])$")
_CRYPTO_PAIR = re.compile(r"^([A-Z0-9]{2,10})-(?:USD|USDT|USDC)$")


def _norm(symbol: str) -> str:
    return (symbol or "").strip().upper()


def crypto_symbol(symbol: str) -> str | None:
    """The crypto base (``BTC``) for a ``BASE-USD`` style pair, else None."""
    s = _norm(symbol)
    m = _CRYPTO_PAIR.match(s)
    return m.group(1) if m else crypto_base(s)


def _override(symbol: str, overrides: Mapping[str, str] | None) -> str | None:
    if not overrides:
        return None
    upper = {_norm(k): v for k, v in overrides.items()}
    return upper.get(_norm(symbol))


def cashtag(symbol: str, overrides: Mapping[str, str] | None = None) -> str | None:
    """``$AAPL``-style cashtag for a symbol, or None when it has no safe mapping."""
    if (hit := _override(symbol, overrides)) is not None:
        return hit
    s = _norm(symbol)
    if base := crypto_symbol(s):
        return f"${base}"
    if m := _CLASS_SHARE.match(s):
        return f"${m.group(1)}.{m.group(2)}"
    return f"${s}" if _PLAIN.match(s) else None


def apewisdom_id(symbol: str, overrides: Mapping[str, str] | None = None) -> str | None:
    """The ticker string ApeWisdom uses (``BRK.B``, ``BTC.X``), or None."""
    if (hit := _override(symbol, overrides)) is not None:
        return hit
    s = _norm(symbol)
    if base := crypto_symbol(s):
        return f"{base}.X"
    if m := _CLASS_SHARE.match(s):
        return f"{m.group(1)}.{m.group(2)}"
    return s if _PLAIN.match(s) else None
