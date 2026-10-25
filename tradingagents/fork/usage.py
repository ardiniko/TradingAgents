"""Per-role usage accounting for fork runs.

Every call a role's LLM facade makes is recorded (calls, tokens, wall ms,
provider, model, ``fallback_from``) in a ``UsageRecorder`` that lives in the
graph's role-LLM cache, and ``write_run_usage`` dumps it to
``<results>/<ticker>/<date>/fork_usage.json`` at the end of ``propagate``.

Tokens come from two places, whichever a provider offers:

* the CLI providers' ``_run`` reply (claude JSON ``usage``, grok's 6-key
  ``usage``), tapped so structured-output calls count too (``tap_cli_usage``);
* ``usage_metadata`` of the AIMessage a chat model produced (OpenAI/chatgpt,
  grok text), read by a callback handler, which also sees the model run that sits
  inside a ``with_structured_output`` chain.

Never records raw CLI text or error messages (MISTAKES #19): errors are reduced
to their fixed category.
"""

import contextlib
import contextvars
import json
import logging
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler

logger = logging.getLogger(__name__)

USAGE_KEY = "__fork_usage__"   # slot in the graph's role-LLM cache
FILE_NAME = "fork_usage.json"
_CURRENT: contextvars.ContextVar["CallUsage | None"] = contextvars.ContextVar("fork_call_usage", default=None)


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


class CallUsage(BaseCallbackHandler):
    """Tokens of one facade call: callback-sourced and CLI-reply-sourced tallies."""

    raise_error = False

    def __init__(self):
        self._lock = threading.Lock()
        self.cb_in = self.cb_out = self.tap_in = self.tap_out = 0
        self.tapped = False

    def on_llm_end(self, response, **kwargs):
        for generations in getattr(response, "generations", None) or []:
            for generation in generations:
                meta = getattr(getattr(generation, "message", None), "usage_metadata", None)
                if isinstance(meta, Mapping):
                    with self._lock:
                        self.cb_in += _int(meta.get("input_tokens"))
                        self.cb_out += _int(meta.get("output_tokens"))

    def add_cli_usage(self, usage: Any) -> None:
        """A CLI reply's ``usage`` dict; cached input tokens count as input."""
        if not isinstance(usage, Mapping):
            return
        with self._lock:
            self.tapped = True
            self.tap_in += (_int(usage.get("input_tokens")) + _int(usage.get("cache_read_input_tokens"))
                            + _int(usage.get("cache_creation_input_tokens")))
            self.tap_out += _int(usage.get("output_tokens"))

    @property
    def tokens(self) -> tuple[int, int]:
        """(input, output); the CLI reply wins over the callback so nothing counts twice."""
        return (self.tap_in, self.tap_out) if self.tapped else (self.cb_in, self.cb_out)


def activate(collector: CallUsage):
    """Make ``collector`` the current call's; returns the token for ``deactivate``."""
    return _CURRENT.set(collector)


def deactivate(token) -> None:
    _CURRENT.reset(token)


def tap_cli_usage(llm: Any) -> Any:
    """Route ``llm._run``'s reply usage (claude/grok CLI chat models) to the current call.

    Idempotent; a no-op for models without a ``_run`` (chatgpt, test doubles).
    """
    run = getattr(llm, "_run", None)
    if not callable(run) or getattr(run, "_usage_tap", False):
        return llm

    def tapped(*args, **kwargs):
        reply = run(*args, **kwargs)
        collector = _CURRENT.get()
        if collector is not None and isinstance(reply, Mapping):
            collector.add_cli_usage(reply.get("usage"))
        return reply

    tapped._usage_tap = True   # type: ignore[attr-defined]
    with contextlib.suppress(AttributeError, TypeError):
        object.__setattr__(llm, "_run", tapped)
    return llm


def _blank() -> dict:
    return {"calls": 0, "failures": 0, "input_tokens": 0, "output_tokens": 0, "wall_ms": 0}


class UsageRecorder:
    """Thread-safe per-role aggregation of one run's LLM calls."""

    def __init__(self):
        self._lock = threading.Lock()
        self._roles: dict[str, dict] = {}

    def reset(self) -> None:
        with self._lock:
            self._roles = {}

    def record(self, role: str, provider: str, model: str, *, ok: bool, wall_ms: int,
               input_tokens: int = 0, output_tokens: int = 0, fallback_from: str | None = None) -> None:
        with self._lock:
            entry = self._roles.setdefault(role, {**_blank(), "provider": None, "model": None,
                                                  "fallback_from": None, "by_provider": {}})
            part = entry["by_provider"].setdefault(provider, {"model": model, **_blank()})
            for target in (entry, part):
                target["wall_ms"] += wall_ms
                target["input_tokens"] += input_tokens
                target["output_tokens"] += output_tokens
                target["calls" if ok else "failures"] += 1
            part["model"] = model
            if ok:
                entry["provider"], entry["model"] = provider, model
                if fallback_from:
                    entry["fallback_from"] = fallback_from

    def snapshot(self, **meta) -> dict:
        with self._lock:
            roles = json.loads(json.dumps(self._roles))
        totals = _blank()
        for entry in roles.values():
            for key in totals:
                totals[key] += entry[key]
        return {**meta, "roles": roles, "totals": totals}


def recorder_for(cache: dict | None) -> UsageRecorder:
    """The recorder living in ``cache`` (created on first use)."""
    if cache is None:
        return UsageRecorder()
    if USAGE_KEY not in cache:
        cache[USAGE_KEY] = UsageRecorder()
    return cache[USAGE_KEY]


def reset_run_usage(cache: dict | None) -> None:
    if cache and USAGE_KEY in cache:
        cache[USAGE_KEY].reset()


def write_run_usage(cache: dict | None, results_dir: Any, ticker: str, trade_date: str) -> Path | None:
    """Write ``<results_dir>/<ticker>/<date>/fork_usage.json``; None when the fork recorded nothing.

    Never raises: accounting must not fail an analysis.
    """
    recorder = cache.get(USAGE_KEY) if cache else None
    if recorder is None:
        return None
    try:
        from tradingagents.dataflows.symbols import safe_ticker_component

        data = recorder.snapshot(ticker=ticker, trade_date=str(trade_date))
        if not data["roles"]:
            return None
        directory = Path(results_dir) / safe_ticker_component(ticker) / str(trade_date)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / FILE_NAME
        path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        return path
    except Exception as exc:   # noqa: BLE001
        logger.warning("fork usage file not written (%s)", type(exc).__name__)
        return None
