"""Fork provider registry: name -> client factory + capabilities.

``llm_clients.factory.create_llm_client`` consults it for providers it does not
know natively. A factory is ``fn(model, *, effort=None, **extra) -> BaseLLMClient``.

``supports_tools`` is about OUR use: a provider that cannot take part in a
bind_tools loop is False even when it emulates ``bind_tools`` (DECISIONS #17).
"""

from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class Capabilities:
    supports_tools: bool


_FACTORIES: dict[str, Callable] = {}
_CAPS: dict[str, Capabilities] = {}


def register(name: str, factory_fn: Callable, *, supports_tools: bool) -> None:
    """Register (or replace) a provider."""
    key = name.lower()
    _FACTORIES[key] = factory_fn
    _CAPS[key] = Capabilities(supports_tools=supports_tools)


def unregister(name: str) -> None:
    _FACTORIES.pop(name.lower(), None)
    _CAPS.pop(name.lower(), None)


def is_registered(name: str) -> bool:
    return name.lower() in _FACTORIES


def get(name: str) -> Callable:
    try:
        return _FACTORIES[name.lower()]
    except KeyError:
        raise ValueError(f"Unsupported LLM provider: {name}") from None


def capabilities(name: str) -> Capabilities:
    try:
        return _CAPS[name.lower()]
    except KeyError:
        raise ValueError(f"Unsupported LLM provider: {name}") from None


def create_registered_client(provider: str, model: str, base_url: str | None = None, **kwargs):
    """Client for a fork-registered provider (the factory.py hook); ValueError when unknown."""
    return get(provider)(model, base_url=base_url, **kwargs)


# --- built-ins -----------------------------------------------------------------------

def _delegate(provider: str, effort_kwarg: str) -> Callable:
    def make(model, *, effort=None, base_url=None, **extra):
        from tradingagents.llm_clients import factory

        if effort:
            extra[effort_kwarg] = effort
        return factory.create_llm_client(provider, model, base_url, **extra)

    return make


def _grok_build(model, *, effort=None, **extra):
    """Placeholder until T1.4 registers the real provider (it replaces this entry)."""
    try:
        from tradingagents.fork.providers import grok_build
    except ImportError:
        raise NotImplementedError("grok_build provider is not installed yet (T1.4)") from None
    return grok_build.create_client(model, effort=effort, **extra)


def _chatgpt(model, *, effort=None, base_url=None, **extra):
    """Fork ChatGPT client: SDK retries pinned to 0 so a 429 reaches the fork fallback chain.

    Upstream forwards ``max_retries`` via openai_client._PASSTHROUGH_KWARGS; the override is
    applied here only, so upstream's own setting is untouched when the fork is off.
    """
    extra["max_retries"] = 0
    return _delegate("chatgpt", "reasoning_effort")(model, effort=effort, base_url=base_url, **extra)


register("chatgpt", _chatgpt, supports_tools=True)
def _claude_code(model, *, effort=None, **extra):
    """The fork client: isolation flags, scrubbed env, typed errors (T1.3)."""
    from tradingagents.fork.providers import claude_args

    return claude_args.create_client(model, effort=effort, **extra)


register("claude_code", _claude_code, supports_tools=False)
register("grok_build", _grok_build, supports_tools=False)
