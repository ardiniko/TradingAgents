"""The owner's watchlist: ``<fork home>/watchlist.toml`` (never committed, MISTAKES #11).

Preferred format is ``symbols = ["SPY", "NVDA", "BTC-USD"]``. The formats ``tickers``,
``watchlist``, ``ticker`` / ``symbol`` (a string, a list, a table of keys, or ``[[ticker]]``
tables with a ``symbol`` / ``ticker`` key) are still accepted. Symbols are upper-cased,
checked against a strict regex, de-duplicated and kept in file order. A missing or unreadable
file is an empty list.
"""

from __future__ import annotations

import logging
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from tradingagents.fork.paths import fork_home

logger = logging.getLogger(__name__)

SYMBOL_RE = re.compile(r"^[A-Z0-9^][A-Z0-9.^=-]{0,14}$")
KEYS = ("symbols", "tickers", "watchlist", "ticker", "symbol")
WARN_ABOVE = 10


@dataclass(frozen=True)
class Watchlist:
    symbols: list[str] = field(default_factory=list)
    invalid: list[str] = field(default_factory=list)   # rejected entries (not safe to print raw)
    warnings: list[str] = field(default_factory=list)
    path: Path | None = None
    exists: bool = False


def watchlist_path(home: Path | None = None) -> Path:
    return (home or fork_home()) / "watchlist.toml"


def _raw_symbols(data: dict) -> list[object]:
    found: list[object] = []

    def add(item: object) -> None:
        if isinstance(item, str):
            found.append(item)
        elif isinstance(item, dict):
            for key in ("symbol", "ticker"):
                if isinstance(item.get(key), str):
                    found.append(item[key])

    for key in KEYS:
        value = data.get(key)
        if isinstance(value, list):
            for item in value:
                add(item)
        elif isinstance(value, dict):
            found.extend(str(k) for k in value)
        else:
            add(value)
    return found


def parse(text: str) -> tuple[list[str], list[str]]:
    """(valid symbols in order, count-safe list of rejected entries). Bad TOML -> nothing."""
    try:
        data = tomllib.loads(text)
    except ValueError:
        return [], []
    symbols: list[str] = []
    invalid: list[str] = []
    for raw in _raw_symbols(data):
        symbol = str(raw).strip().upper()
        if not SYMBOL_RE.match(symbol):
            invalid.append(symbol[:20])
        elif symbol not in symbols:
            symbols.append(symbol)
    return symbols, invalid


def load(home: Path | None = None) -> Watchlist:
    """Read the watchlist; never raises."""
    path = watchlist_path(home)
    try:
        text = path.read_text("utf-8")
    except OSError:
        return Watchlist(path=path)
    symbols, invalid = parse(text)
    warnings = []
    if invalid:
        warnings.append(f"ignored {len(invalid)} invalid watchlist entr{'y' if len(invalid) == 1 else 'ies'}")
    if len(symbols) > WARN_ABOVE:
        warnings.append(f"watchlist has {len(symbols)} symbols (more than {WARN_ABOVE}): "
                        "a daily run will take a long time and use a lot of quota")
    for message in warnings:
        logger.warning(message)
    return Watchlist(symbols=symbols, invalid=invalid, warnings=warnings, path=path, exists=True)


def read_symbols(home: Path | None = None) -> list[str]:
    """Ordered, de-duplicated, validated symbols (empty when the file is missing)."""
    return load(home).symbols
