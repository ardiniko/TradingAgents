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
        # provider invocations seen inside this facade call (T2.9): by callback and by CLI tap
        self.cb_starts = self.cb_errors = self.tap_runs = self.tap_errors = 0

    def on_chat_model_start(self, serialized, messages, **kwargs):
        with self._lock:
            self.cb_starts += 1

    def on_llm_start(self, serialized, prompts, **kwargs):
        with self._lock:
            self.cb_starts += 1

    def on_llm_error(self, error, **kwargs):
        with self._lock:
            self.cb_errors += 1

    def note_run(self, ok: bool) -> None:
        """One CLI ``_run`` happened (the tap); ``ok`` False when it raised."""
        with self._lock:
            self.tap_runs += 1
            if not ok:
                self.tap_errors += 1

    def invocations(self, *, failed: bool = False, typed: bool = False) -> tuple[int, int]:
        """``(succeeded, failed)`` provider invocations of this facade call.

        Counted where the provider is invoked (callback start/error, CLI ``_run``), so a
        structured attempt that errors and the free-text retry upstream makes each count, and
        so does a LangChain-internal retry. The larger of the two sources wins (they see the
        same invocations). Nothing seen (a test double): one invocation, ok unless ``failed``.
        A typed provider error nobody saw as an invocation error still counts one failure.
        """
        with self._lock:
            starts, errors = max(self.cb_starts, self.tap_runs), max(self.cb_errors, self.tap_errors)
        if starts == 0:
            return (0, 1) if failed else (1, 0)
        errors = min(errors, starts)
        if failed and typed and errors == 0:
            errors = 1
        return starts - errors, errors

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
        collector = _CURRENT.get()
        try:
            reply = run(*args, **kwargs)
        except BaseException:
            if collector is not None:
                collector.note_run(False)
            raise
        if collector is not None:
            collector.note_run(True)
            if isinstance(reply, Mapping):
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
               input_tokens: int = 0, output_tokens: int = 0, fallback_from: str | None = None,
               calls: int | None = None, failures: int | None = None) -> None:
        """One facade call. ``calls``/``failures`` override the default one-or-the-other count
        with the provider invocations the call really made (T2.9); ``ok`` still says whether
        the facade call as a whole was served."""
        n_ok = calls if calls is not None else (1 if ok else 0)
        n_fail = failures if failures is not None else (0 if ok else 1)
        with self._lock:
            entry = self._roles.setdefault(role, {**_blank(), "provider": None, "model": None,
                                                  "fallback_from": None, "by_provider": {}})
            part = entry["by_provider"].setdefault(provider, {"model": model, **_blank()})
            for target in (entry, part):
                target["wall_ms"] += wall_ms
                target["input_tokens"] += input_tokens
                target["output_tokens"] += output_tokens
                target["calls"] += n_ok
                target["failures"] += n_fail
            part["model"] = model
            if ok:
                entry["provider"], entry["model"] = provider, model
                if fallback_from:
                    entry["fallback_from"] = fallback_from

    def record_external(self, name: str, provider: str, model: str, usage: Any, status: str,
                        reason: str | None = None) -> None:
        """A non-LLM-facade provider call (the X fetch): one call, its own token tally and status.

        ``usage`` is the provider's usage dict (``wall_ms`` plus grok's token keys); only ints
        are read. Only the fixed ``status``/``reason`` categories are stored (MISTAKES #19).
        """
        usage = usage if isinstance(usage, Mapping) else {}
        tokens_in = (_int(usage.get("input_tokens")) + _int(usage.get("cache_read_input_tokens"))
                     + _int(usage.get("cache_creation_input_tokens")))
        tokens_out = _int(usage.get("output_tokens"))
        total = _int(usage.get("total_tokens")) or tokens_in + tokens_out
        wall_ms = _int(usage.get("wall_ms"))
        with self._lock:
            entry = self._roles.setdefault(name, {**_blank(), "provider": provider, "model": model,
                                                  "fallback_from": None, "by_provider": {},
                                                  "total_tokens": 0, "status": None, "reason": None})
            part = entry["by_provider"].setdefault(provider, {"model": model, **_blank()})
            counter = "calls" if status == "ok" else "failures"   # calls = successful invocations
            for target in (entry, part):
                target[counter] += 1
                target["wall_ms"] += wall_ms
                target["input_tokens"] += tokens_in
                target["output_tokens"] += tokens_out
            entry["total_tokens"] = entry.get("total_tokens", 0) + total
            entry["provider"], entry["model"], part["model"] = provider, model, model
            entry["status"], entry["reason"] = str(status), (str(reason) if reason else None)

    def snapshot(self, **meta) -> dict:
        with self._lock:
            roles = json.loads(json.dumps(self._roles))
        totals = _blank()
        for entry in roles.values():
            for key in totals:
                totals[key] += entry[key]
            entry["invocations"] = entry["calls"] + entry["failures"]
        totals["invocations"] = totals["calls"] + totals["failures"]
        return {**meta, "roles": roles, "totals": totals}


_ACTIVE: UsageRecorder | None = None   # the recorder of the run in progress (RoleLLM's)


def set_active(recorder: UsageRecorder | None) -> None:
    global _ACTIVE
    _ACTIVE = recorder


def record_external(name: str, provider: str, model: str, usage: Any, status: str,
                    reason: str | None = None) -> bool:
    """Record a non-facade provider call on the current run's recorder (the one RoleLLM uses).

    No recorder (fork off, or no graph built) is a no-op. Never raises. Returns whether recorded.
    """
    recorder = _ACTIVE
    if recorder is None:
        return False
    try:
        recorder.record_external(name, provider, model, usage, status, reason)
        return True
    except Exception as exc:   # noqa: BLE001 - accounting must not fail an analysis
        logger.warning("external usage not recorded (%s)", type(exc).__name__)
        return False


def recorder_for(cache: dict | None) -> UsageRecorder:
    """The recorder living in ``cache`` (created on first use); it becomes the active one."""
    if cache is None:
        return UsageRecorder()
    if USAGE_KEY not in cache:
        cache[USAGE_KEY] = UsageRecorder()
    set_active(cache[USAGE_KEY])
    return cache[USAGE_KEY]


def reset_run_usage(cache: dict | None) -> None:
    if cache and USAGE_KEY in cache:
        cache[USAGE_KEY].reset()
        set_active(cache[USAGE_KEY])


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
