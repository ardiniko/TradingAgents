"""Grok through the local ``grok`` CLI (SuperGrok subscription): text and JSON schema, no tools.

Each call runs ``grok --prompt-file <tmp> --output-format json --tools ""`` once from a
fresh empty temp directory. ``--prompt-file`` alone starts a headless run (a bare ``-p``
needs an inline prompt, which would put the prompt in argv). Tools stay off (``--tools ""``
also turns X search off, MISTAKES #13), the permission mode stays at its default, and
``--always-approve`` is never passed (MISTAKES #14). The X fetch is a separate module.

Errors carry a return code and a fixed category only, never CLI stdout/stderr
(MISTAKES #19). Stderr that says a ``--tools`` entry "names no tool" fails closed
(MISTAKES #17). Typed errors are raised outside any ``except`` block so neither
``__cause__`` nor ``__context__`` can hold CLI text.

User-level config probe (grok 1.0.70, ``grok inspect`` from an empty temp dir, no model
calls). Headless grok still discovers: ``$GROK_HOME/config.toml``; global ``~/.claude/CLAUDE.md``
and Claude/Cursor skills, rules, agents, MCP (``~/.claude.json``) and hooks
(``~/.claude/settings.json``); cross-session memory; user plugins (and their hooks and skills)
and ``$GROK_HOME`` rules/skills/agents. ``isolate_env`` turns off memory (``GROK_MEMORY=0``)
and every ``GROK_{CLAUDE,CURSOR}_{AGENTS,HOOKS,MCPS,RULES,SKILLS}_ENABLED=0`` scan.
Those switches left user plugins (and their hooks), ``config.toml`` and native ``$GROK_HOME``
rules/skills/agents/MCP loading, so T2.10 (DECISIONS #47) adds ``isolated_env``: ``HOME`` and
``GROK_HOME`` point at a fresh temp dir whose ``.grok/`` holds only a symlink ``auth.json`` to
the real login. ``grok inspect`` there shows no plugins, hooks, MCP, agents or permission rules
(docs/probes/2026-10-25-grok-isolation.md). Every grok call from the app uses it.
"""

import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableLambda

from tradingagents.fork.errors import ProviderAuthError, ProviderError, ProviderRateLimited

logger = logging.getLogger(__name__)

USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "reasoning_tokens",
    "total_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)

DEFAULT_TIMEOUT = 180.0

# Short fixed system prompt used with --system-prompt-override. The role's own system
# prompt travels in the prompt file, so argv never carries role or market text.
GENERIC_SYSTEM = (
    "You are a precise text-completion engine. Follow the instructions in the user message "
    "exactly and reply with only what they ask for."
)

# Public: matches grok's "<flag> name(s) no tool" warning (a tool name grok does not know).
NO_TOOL_RE = re.compile(r"names?\s+no\s+tool", re.I)
_NO_TOOL = NO_TOOL_RE  # private alias kept for existing importers
_CAPACITY = re.compile(
    r"at capacity|over.?capacity|overloaded|capacity (?:limit|exceeded)|"
    r"\b5\d\d\b[^\n]{0,60}capacity|\b503\b[^\n]{0,60}(?:unavailable|overload)",
    re.I,
)
_RATE = re.compile(r"rate.?limit|\b429\b|too many requests|quota|usage limit", re.I)
_AUTH = re.compile(
    r"not logged in|log ?in|unauthori[sz]ed|\b401\b|\b403\b|expired|authenticat|credential", re.I
)


# Even an EMPTY XAI_API_KEY switches grok from the grok.com subscription to API-key mode.
# Every XAI_* var is dropped (key, base URL, ...), by prefix.
API_PREFIX = "XAI_"

# Env switches that stop grok scanning foreign/user-level config (probed with `grok inspect`).
# (``isolated_env`` also moves HOME/GROK_HOME to a per-run dir that links only auth.json.)
ISOLATION_ENV = {
    "GROK_MEMORY": "0",
    "GROK_DISABLE_AUTOUPDATER": "1",  # no background self-update swapping the pinned binary
    **{
        f"GROK_{vendor}_{kind}_ENABLED": "0"
        for vendor in ("CLAUDE", "CURSOR")
        for kind in ("AGENTS", "HOOKS", "MCPS", "RULES", "SKILLS")
    },
}


def scrub_env(env: Mapping[str, str]) -> dict[str, str]:
    """A copy of ``env`` without XAI_* API-billing vars (HOME, PATH, GROK_HOME kept). Never logged."""
    return {k: v for k, v in env.items() if not k.startswith(API_PREFIX)}


def isolate_env(env: Mapping[str, str]) -> dict[str, str]:
    """``scrub_env`` plus the switches that turn off memory and Claude/Cursor config scanning."""
    return {**scrub_env(env), **ISOLATION_ENV}


def auth_source(env: Mapping[str, str]) -> Path:
    """Where the real login file lives (``$GROK_HOME/auth.json``, default ``~/.grok``).

    Only the path is computed. The fork never opens it (MISTAKES #4)."""
    home = env.get("GROK_HOME")
    if not home:
        home = os.path.join(env.get("HOME") or os.path.expanduser("~"), ".grok")
    return Path(home) / "auth.json"


@contextlib.contextmanager
def isolated_env(env: Mapping[str, str]) -> Iterator[dict[str, str]]:
    """``isolate_env`` plus a fresh per-run ``HOME`` and ``GROK_HOME`` (DECISIONS #47).

    ``<tmp>/.grok/`` holds one SYMLINK, ``auth.json`` -> the real login file, so grok still
    authenticates but finds no ``config.toml``, MCP declarations, user plugins/hooks/agents or
    ``~/.claude`` settings (``HOME`` moved). The link is never opened by this process. The dir
    is deleted when the run ends. A grok that replaced the link with a real file or wrote another
    ``auth*`` file (token refresh, T2.11) leaves a marker (``refresh_marker``) and a log line by
    category only: names are listed, content is never read or copied.
    """
    base = isolate_env(env)
    source = auth_source(env)
    with tempfile.TemporaryDirectory(prefix="grok-", dir=_tmp_parent()) as home:
        grok_home = Path(home) / ".grok"
        grok_home.mkdir(mode=0o700)
        linked = False
        with contextlib.suppress(OSError):
            (grok_home / "auth.json").symlink_to(source)
            linked = True
        try:
            yield {**base, "HOME": home, "GROK_HOME": str(grok_home)}
        finally:  # also on timeout / error paths
            if _auth_refreshed(grok_home, linked):
                restored = linked and _restore_auth(grok_home / "auth.json", source)
                _record_refresh(restored)


def _tmp_parent() -> str | None:
    """``<fork home>/tmp`` (0700): same filesystem as the real ``~/.grok`` in the usual layout."""
    try:
        from tradingagents.fork.paths import fork_home

        parent = fork_home() / "tmp"
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        return str(parent)
    except OSError:
        return None


def _restore_auth(new: Path, source: Path) -> bool:
    """Atomic rename of a grok-written auth file over the real one. Never opens or copies it.

    Mode is taken from the real file by ``stat`` (default 0600). False when it cannot be done
    (cross-device, missing target dir, ...): the caller then only warns."""
    try:
        if new.is_symlink() or not new.is_file():
            return False
        try:
            mode = source.stat().st_mode & 0o777
        except OSError:
            mode = 0o600
        os.chmod(new, mode)
        os.replace(new, source)
        return True
    except OSError:
        return False


REFRESH_CATEGORY = "grok_auth_refreshed_in_isolation"
REFRESH_MARKER_NAME = "grok_auth_refreshed"
REFRESH_MARKER_BODY = "refresh_in_isolation"


def refresh_marker() -> Path:
    """``<fork home>/state/grok_auth_refreshed``: ISO timestamp + a fixed word, nothing else."""
    from tradingagents.fork.paths import fork_home

    return fork_home() / "state" / REFRESH_MARKER_NAME


def _auth_refreshed(grok_home: Path, linked: bool) -> bool:
    """Did grok replace the auth link or add another ``auth*`` file? Names and lstat only."""
    try:
        link = grok_home / "auth.json"
        if linked and not link.is_symlink():  # replaced by a real file (or removed)
            return True
        return any(
            entry.name.startswith("auth") and entry.name != "auth.json"
            for entry in os.scandir(grok_home)
        )
    except OSError:
        return False


def _record_refresh(restored: bool = False) -> None:
    logger.warning("%s restored=%s", REFRESH_CATEGORY, restored)
    try:
        from datetime import UTC, datetime

        marker = refresh_marker()
        marker.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).isoformat(timespec="seconds")
        marker.write_text(f"{stamp}\n{REFRESH_MARKER_BODY}\n", encoding="utf-8")
    except Exception:  # a failed marker must never fail the run
        logger.warning("%s marker_write_failed", REFRESH_CATEGORY)


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            part.get("text", "") if isinstance(part, dict) else str(part) for part in content
        )
    return str(content)


def render_prompt(messages: list[BaseMessage]) -> str:
    """System, human and AI turns written out as one deterministic text prompt."""
    system, turns = [], []
    for message in messages:
        if isinstance(message, SystemMessage):
            system.append(_text(message.content))
        elif isinstance(message, ToolMessage):
            turns.append(f"[Tool result: {message.name or 'tool'}]\n{_text(message.content)}")
        elif isinstance(message, AIMessage):
            turns.append(f"[Assistant]\n{_text(message.content)}")
        elif isinstance(message, HumanMessage):
            turns.append(f"[User]\n{_text(message.content)}")
        else:
            turns.append(f"[{message.type.title()}]\n{_text(message.content)}")
    parts = []
    if system:
        parts.append("[System]\n" + "\n\n".join(system))
    parts.extend(turns)
    return "\n\n".join(parts)


def classify_failure(returncode: int, stderr: str, stdout: str) -> ProviderError:
    """Typed error from a failed run. Keeps the category and return code only.

    Order: rate limit, auth, xAI capacity (``provider_capacity``: HTTP 5xx "at capacity" /
    "overloaded" signals, so callers can tell it from a timeout), else ``cli_error``.
    """
    blob = f"{stderr}\n{stdout}"
    if _RATE.search(blob):
        return ProviderRateLimited(returncode=returncode)
    if _AUTH.search(blob):
        return ProviderAuthError(returncode=returncode)
    if is_capacity_text(blob):
        return ProviderError("provider_capacity", returncode)
    return ProviderError("cli_error", returncode)


def is_capacity_text(text: str) -> bool:
    """Whether CLI output carries an xAI capacity/overload signal (never stored or returned)."""
    return bool(_CAPACITY.search(text or ""))


def json_in_text(text: str) -> Any:
    """Parse a JSON object out of model text (bare, fenced, or surrounded by prose).

    Raises ``ProviderError("invalid_output")`` when no candidate parses."""
    candidates = [text.strip()]
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S | re.I)
    if fence:
        candidates.append(fence.group(1).strip())
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            return json.loads(candidate)
        except ValueError:
            continue
    raise ProviderError("invalid_output", 0)


# Private names kept as aliases for existing importers.
_classify = classify_failure
_json_in_text = json_in_text


def _usage(reply: dict) -> dict:
    raw = reply.get("usage") if isinstance(reply.get("usage"), dict) else {}
    return {key: int(raw.get(key) or 0) for key in USAGE_KEYS}


def _usage_metadata(usage: dict) -> dict:
    """LangChain ``usage_metadata``: grok's input_tokens is uncached only, so add the caches."""
    cache_read = usage["cache_read_input_tokens"]
    cache_create = usage["cache_creation_input_tokens"]
    inp = usage["input_tokens"] + cache_read + cache_create
    return {
        "input_tokens": inp,
        "output_tokens": usage["output_tokens"],
        "total_tokens": usage["total_tokens"] or inp + usage["output_tokens"],
        "input_token_details": {"cache_read": cache_read, "cache_creation": cache_create},
        "output_token_details": {"reasoning": usage["reasoning_tokens"]},
    }


class ChatGrokBuild(BaseChatModel):
    """A chat model that answers through ``grok`` headless mode, with every tool off."""

    model: str = "grok-4.7"
    effort: str | None = None
    timeout: float = DEFAULT_TIMEOUT
    grok_bin: str = "grok"
    override_system: bool = False

    @property
    def _llm_type(self) -> str:
        return "grok_build"

    def build_argv(self, prompt_file: str, schema: dict | None = None) -> list[str]:
        argv = [
            self.grok_bin,
            "--prompt-file", prompt_file,
            "--output-format", "json",
            "--tools", "",
            "-m", self.model,
        ]
        if self.effort:
            argv += ["--effort", self.effort]
        if self.override_system:
            argv += ["--system-prompt-override", GENERIC_SYSTEM]
        if schema is not None:
            argv += ["--json-schema", json.dumps(schema, sort_keys=True)]
        return argv

    def _run(self, prompt: str, schema: dict | None = None) -> dict:
        # The cwd stays empty; the prompt file sits in a second throwaway dir, deleted after.
        with (
            tempfile.TemporaryDirectory(prefix="ta-grok-cwd-") as cwd,
            tempfile.TemporaryDirectory(prefix="ta-grok-prompt-") as prompt_dir,
        ):
            prompt_path = os.path.join(prompt_dir, "prompt.txt")
            with open(prompt_path, "w", encoding="utf-8") as fh:
                fh.write(prompt)
            failure: ProviderError | None = None
            done = None
            try:
                with isolated_env(os.environ) as env:  # fresh HOME/GROK_HOME, auth symlink only
                    done = subprocess.run(
                        self.build_argv(prompt_path, schema),
                        capture_output=True,
                        text=True,
                        timeout=self.timeout,
                        cwd=cwd,
                        stdin=subprocess.DEVNULL,
                        env=env,
                    )
            except subprocess.TimeoutExpired:
                failure = ProviderError("timeout")
            except FileNotFoundError:
                failure = ProviderError("not_installed")
            except OSError:
                failure = ProviderError("spawn_failed")
        # Typed errors are raised outside any except block so __context__ stays empty.
        if failure is not None:
            raise failure
        stderr, stdout = done.stderr or "", done.stdout or ""
        if _NO_TOOL.search(stderr):  # fail closed even on exit 0 (MISTAKES #17)
            raise ProviderError("tools_unverified", done.returncode)
        if done.returncode != 0:
            raise _classify(done.returncode, stderr, stdout)
        reply = None
        with contextlib.suppress(ValueError):
            reply = json.loads(stdout)
        if not isinstance(reply, dict):
            raise ProviderError("bad_output", done.returncode)
        if reply.get("error") or reply.get("is_error"):
            raise _classify(done.returncode, "", json.dumps(reply.get("error", "")))
        return reply

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        reply = self._run(render_prompt(messages))
        return ChatResult(generations=[ChatGeneration(message=self._message(reply))])

    def _message(self, reply: dict, content: str | None = None) -> AIMessage:
        usage = _usage(reply)
        return AIMessage(
            content=reply.get("text", "") if content is None else content,
            usage_metadata=_usage_metadata(usage),
            response_metadata={
                "model": self.model,
                "usage": usage,
                "cost_usd": reply.get("total_cost_usd"),
                "stop_reason": reply.get("stopReason"),
            },
        )

    def bind_tools(self, tools, **kwargs):
        raise NotImplementedError("grok_build has no tool calling; map tool roles to chatgpt")

    def with_structured_output(self, schema, **kwargs):
        json_schema = schema.model_json_schema() if hasattr(schema, "model_json_schema") else schema

        def call(prompt):
            if isinstance(prompt, str):
                messages = [HumanMessage(content=prompt)]
            elif hasattr(prompt, "to_messages"):
                messages = prompt.to_messages()
            else:
                messages = [
                    m if isinstance(m, BaseMessage)
                    else SystemMessage(content=m["content"]) if m.get("role") == "system"
                    else HumanMessage(content=m["content"])
                    for m in prompt
                ]
            reply = self._run(render_prompt(messages), json_schema)
            out = reply.get("structured_output")
            if out is None:
                out = _json_in_text(reply.get("text") or "")
            if hasattr(schema, "model_validate"):
                try:
                    return schema.model_validate(out)
                except ValueError:
                    pass
                raise ProviderError("invalid_output", 0)
            return out

        return RunnableLambda(call)


def create_client(model: str, effort: str | None = None, **kw) -> ChatGrokBuild:
    """Registry factory: the chat model itself. Unknown extras (base_url, ...) are ignored."""
    fields: dict[str, Any] = {"model": model, "effort": effort}
    fields["grok_bin"] = kw.get("grok_bin") or os.environ.get("GROK_BIN") or (
        shutil.which("grok") or "grok"
    )
    for key in ("timeout", "override_system", "callbacks"):
        if kw.get(key) is not None:
            fields[key] = kw[key]
    return ChatGrokBuild(**fields)
