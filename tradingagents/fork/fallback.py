"""The role LLM facade: a fallback chain plus usage accounting.

``llm_for`` hands each role a ``RoleLLM``. It is a Runnable that answers
``invoke``, ``bind_tools`` and ``with_structured_output`` like the chat model it
fronts (``prompt | llm`` works), and unknown attributes (``model``, ...) read
through to the role's primary model.

A call goes to the role's providers in order. A ``ProviderRateLimited`` or
``ProviderAuthError`` moves on to the next one; any other error (a generic
``ProviderError``, validation, a bug) propagates untouched. Providers that
cannot do tools are skipped once tools are bound, so a tool role never reaches a
CLI provider. Only the failed provider's name and the error's fixed category are
logged (MISTAKES #19).
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from langchain_core.runnables import Runnable
from langchain_core.runnables.config import merge_configs

from . import usage
from .errors import ProviderAuthError, ProviderRateLimited

logger = logging.getLogger(__name__)

FALLBACK_ON = (ProviderRateLimited, ProviderAuthError)


def _typed(exc: BaseException) -> ProviderRateLimited | ProviderAuthError | None:
    """The fallback-triggering typed error for ``exc``, or None to let it propagate.

    Fork errors pass through. The ChatGPT plan client's native errors are mapped by
    a lazy isinstance (no hard import at module load): openai 429 -> rate limited;
    openai 401/403 and ChatGPTAuthError (incl. ChatGPTUnreachable) -> auth. Other
    openai errors (400, validation, 5xx, connection) are deliberately NOT mapped.
    The result is built fresh so no raw provider text travels with it.
    """
    if isinstance(exc, FALLBACK_ON):
        return exc
    try:
        import openai

        from tradingagents.llm_clients.chatgpt_auth import ChatGPTAuthError
    except ImportError:
        return None
    if isinstance(exc, openai.RateLimitError):
        return ProviderRateLimited(returncode=getattr(exc, "status_code", None))
    if isinstance(exc, (openai.AuthenticationError, openai.PermissionDeniedError)):
        return ProviderAuthError(returncode=getattr(exc, "status_code", None))
    if isinstance(exc, ChatGPTAuthError):
        return ProviderAuthError()
    return None


@dataclass
class Slot:
    """One provider/model in a role's chain; its chat model is built on first use."""

    provider: str
    model: str
    supports_tools: bool
    build: Callable[[], Any]
    _llm: Any = field(default=None, repr=False)

    def get(self) -> Any:
        if self._llm is None:
            self._llm = usage.tap_cli_usage(self.build())
        return self._llm


class _Chain(Runnable):
    """Runs ``make(llm)`` along the slots; ``make`` picks what to call on each model."""

    def __init__(self, role: str, slots: list[Slot], recorder: usage.UsageRecorder,
                 make: Callable[[Any], Any], needs_tools: bool = False):
        self.role, self.slots, self.recorder = role, slots, recorder
        self._make, self._needs_tools = make, needs_tools

    @property
    def InputType(self) -> Any:   # noqa: N802 (Runnable API)
        return Any

    @property
    def OutputType(self) -> Any:   # noqa: N802
        return Any

    def invoke(self, input: Any, config: Any = None, **kwargs: Any) -> Any:
        eligible = [s for s in self.slots if s.supports_tools or not self._needs_tools]
        failed_from, last = None, None
        for slot in eligible:
            collector = usage.CallUsage()
            token = usage.activate(collector)
            started = time.monotonic()
            typed = None
            try:
                runnable = self._make(slot.get())
                result = runnable.invoke(input, merge_configs(config, {"callbacks": [collector]}), **kwargs)
            except Exception as exc:
                typed = _typed(exc)
                if typed is None:
                    # a failed invocation still happened: count it, then propagate untouched (T2.9)
                    self._record(slot, collector, started, ok=False, typed=False)
                    raise
            finally:
                usage.deactivate(token)
            if typed is not None:
                # handled outside the except block: the typed error has no __cause__/__context__
                self._record(slot, collector, started, ok=False, typed=True)
                logger.warning("role %s: provider %s failed (%s); trying the next in its chain",
                               self.role, slot.provider, typed.category)
                failed_from, last = failed_from or slot.provider, typed
                continue
            self._record(slot, collector, started, ok=True, fallback_from=failed_from)
            if failed_from:
                logger.info("role %s: served by %s, fallback_from=%s", self.role, slot.provider, failed_from)
            return result
        if last is None:
            raise RuntimeError(f"role '{self.role}' has no provider capable of this call")
        raise last

    def _record(self, slot: Slot, collector: usage.CallUsage, started: float, *, ok: bool,
                fallback_from: str | None = None, typed: bool = False) -> None:
        tokens_in, tokens_out = collector.tokens
        # calls/failures are the provider invocations this facade call made (tap/callback level)
        calls, failures = collector.invocations(failed=not ok, typed=typed)
        self.recorder.record(self.role, slot.provider, slot.model, ok=ok,
                             wall_ms=round((time.monotonic() - started) * 1000),
                             input_tokens=tokens_in, output_tokens=tokens_out, fallback_from=fallback_from,
                             calls=calls, failures=failures)


class RoleLLM(_Chain):
    """A role's LLM: ``slots[0]`` is the primary, the rest its fallbacks in order."""

    def __init__(self, role: str, slots: list[Slot], recorder: usage.UsageRecorder):
        super().__init__(role, slots, recorder, make=lambda llm: llm)

    def bind_tools(self, tools: Any, **kwargs: Any) -> Runnable:
        return _Chain(self.role, self.slots, self.recorder,
                      lambda llm: llm.bind_tools(tools, **kwargs), needs_tools=True)

    def with_structured_output(self, schema: Any, **kwargs: Any) -> Runnable:
        return _Chain(self.role, self.slots, self.recorder,
                      lambda llm: llm.with_structured_output(schema, **kwargs))

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_") or name in ("role", "slots", "recorder"):
            raise AttributeError(name)
        return getattr(self.slots[0].get(), name)
