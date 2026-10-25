"""Roles, the default role map, and the ``llm_for(role)`` seam.

A role is one LLM-consuming node of the graph (see ``graph/setup.py``, plus the
memory reflector in ``graph/trading_graph.py``). With the fork off, ``llm_for``
hands back the tier LLM upstream passes today, unchanged.
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .errors import RoleCapabilityError
from .providers import registry

ROLES = (
    "market_analyst",
    "sentiment_analyst",
    "news_analyst",
    "fundamentals_analyst",
    "bull_researcher",
    "bear_researcher",
    "research_manager",
    "trader",
    "aggressive_debator",
    "conservative_debator",
    "neutral_debator",
    "portfolio_manager",
    "memory_reflection",
)

# Roles whose node calls ``llm.bind_tools`` (agents/analysts/turn.py). The sentiment
# analyst does not: it gets prefetched data (agents/analysts/sentiment_analyst.py).
TOOL_ROLES = frozenset({"market_analyst", "news_analyst", "fundamentals_analyst"})


@dataclass(frozen=True)
class RoleSpec:
    provider: str
    model: str
    effort: str | None = None
    fallback: tuple["RoleSpec", ...] = field(default=())

    def __post_init__(self):
        object.__setattr__(self, "fallback", tuple(self.fallback or ()))


# Model ids resolved 2026-10-25 from the signed-in plan's model list (DECISIONS).
CHATGPT_QUICK = "gpt-6-luna"
CHATGPT_DEEP = "gpt-6.1-sol"
GROK_MODEL = "grok-4.7"


def _spec(provider, model, *fallback):
    return RoleSpec(provider, model, fallback=tuple(RoleSpec(p, m) for p, m in fallback))


_QUICK = ("chatgpt", CHATGPT_QUICK)
_SONNET = ("claude_code", "sonnet")
_OPUS = ("claude_code", "opus")

# docs/ARCHITECTURE.md "Default role map".
DEFAULT_ROLE_MAP: dict[str, RoleSpec] = {
    "market_analyst": _spec(*_QUICK),
    "news_analyst": _spec(*_QUICK),
    "fundamentals_analyst": _spec(*_QUICK),
    "sentiment_analyst": _spec("grok_build", GROK_MODEL, _QUICK),
    "bull_researcher": _spec(*_QUICK, _SONNET),
    "bear_researcher": _spec(*_QUICK, _SONNET),
    "research_manager": _spec("chatgpt", CHATGPT_DEEP, _OPUS),
    "trader": _spec("chatgpt", CHATGPT_DEEP, _OPUS),
    "aggressive_debator": _spec(*_QUICK, _SONNET),
    "conservative_debator": _spec(*_QUICK, _SONNET),
    "neutral_debator": _spec(*_QUICK, _SONNET),
    "portfolio_manager": _spec(*_OPUS, ("chatgpt", CHATGPT_DEEP)),
    "memory_reflection": _spec(*_QUICK),
}


def validate_roles(role_map: Mapping[str, RoleSpec], only: Any = None) -> None:
    """Raise ``RoleCapabilityError`` when a tool role maps (primary or fallback) to a toolless provider."""
    for role in only if only is not None else role_map:
        if role not in TOOL_ROLES:
            continue
        spec = role_map[role]
        for candidate in (spec, *spec.fallback):
            if not registry.capabilities(candidate.provider).supports_tools:
                raise RoleCapabilityError(
                    f"role '{role}' uses tools, but provider '{candidate.provider}' cannot do tool calling; "
                    f"map '{role}' to a tool-capable provider such as chatgpt")


def _build(spec: RoleSpec, extra: Mapping[str, Any]):
    client = registry.get(spec.provider)(spec.model, effort=spec.effort, **extra)
    return client.get_llm()


def llm_for(role: str, *, default_llm: Any, config: Mapping[str, Any], cache: dict | None = None,
            extra: Mapping[str, Any] | None = None, environ: Mapping[str, str] | None = None):
    """The LLM for ``role``.

    Fork off (no ``config["fork"]``, no ``TRADINGAGENTS_FORK=1``): ``default_llm``,
    the very same object. Fork on: the role's primary provider/model from the role
    map, built through the registry and shared via ``cache`` between roles with the
    same spec. The role's capabilities are validated first.
    """
    from .config import load_fork_config

    if role not in ROLES:
        raise ValueError(f"unknown role '{role}'")
    loaded = load_fork_config(config, os.environ if environ is None else environ)
    if loaded is None:
        return default_llm
    validate_roles(loaded.roles, only=[role])
    spec = loaded.roles[role]
    extra = dict(extra or {})
    key = (spec.provider, spec.model, spec.effort, tuple(sorted((k, id(v)) for k, v in extra.items())))
    if cache is None:
        return _build(spec, extra)
    if key not in cache:
        cache[key] = _build(spec, extra)
    return cache[key]
