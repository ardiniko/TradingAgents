"""Fork client for ``claude_code``: isolation argv, scrubbed env, typed errors.

Wraps upstream PR #1564's ``ChatClaudeCode`` (unchanged apart from the
``extra_args`` / ``env`` seam). Registry wiring: the ``claude_code`` entry's
factory should be ``claude_args.create_client`` (imported lazily), signature
``create_client(model, *, effort=None, **extra)``.

Callers only ever see ``ProviderRateLimited`` / ``ProviderAuthError`` /
``ProviderError`` carrying a return code and a fixed category, never raw CLI
text (MISTAKES #19).
"""

import os
import re
import shutil
import subprocess
from collections.abc import Mapping
from typing import Any

from tradingagents.fork.errors import ProviderAuthError, ProviderError, ProviderRateLimited
from tradingagents.llm_clients.claude_code_client import ChatClaudeCode, ClaudeCodeClient

EXTRA_ARGS = ["--disable-slash-commands", "--exclude-dynamic-system-prompt-sections"]
# Session vars the parent Claude Code leaks into children; the OAuth token is a credential.
_KEEP = frozenset({"CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR"})

_RATE = re.compile(r"rate.?limit|usage limit|limit reached|too many requests|\b429\b|overloaded", re.I)
_AUTH = re.compile(
    r"not logged in|/login|invalid (credentials|api key|token)|authentication|unauthori[sz]ed"
    r"|\b401\b|expired|credentials",
    re.I,
)
_EXIT = re.compile(r"\(exit (-?\d+)\)")
_NOT_FOUND = re.compile(r"needs the Claude Code CLI", re.I)


# API-billing switches: any value (even empty) moves claude off the subscription (T1.8).
API_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")


def scrub_env(env: Mapping[str, str]) -> dict[str, str]:
    """A copy of ``env`` without session vars (CLAUDECODE / CLAUDE_CODE_*) or API-billing vars.

    The OAuth token and config dir are kept. Values are never logged.
    """
    return {
        k: v
        for k, v in env.items()
        if k not in API_VARS and not k.startswith("ANTHROPIC_")
        and (k in _KEEP or not (k == "CLAUDECODE" or k.startswith("CLAUDE_CODE_")))
    }


def classify(text: str) -> type[ProviderError]:
    if _RATE.search(text):
        return ProviderRateLimited
    if _AUTH.search(text) or _NOT_FOUND.search(text):
        return ProviderAuthError
    return ProviderError


class ForkChatClaudeCode(ChatClaudeCode):
    """``ChatClaudeCode`` whose failures are typed and free of raw CLI text."""

    def _run(self, system: str, prompt: str, schema: dict | None) -> dict:
        # The typed error is raised after the try block, so no raw CLI text stays reachable
        # through __context__ (``from None`` only hides it from the traceback).
        failure: ProviderError
        try:
            return super()._run(system, prompt, schema)
        except subprocess.TimeoutExpired:
            failure = ProviderError("timeout")
        except FileNotFoundError:
            failure = ProviderAuthError("not_installed")
            # Keep the established fixed message (test_claude_isolation matches it).
            failure.args = ("not_installed: claude CLI not found",)
        except OSError:  # E2BIG, PermissionError, ...: a spawn problem, not a fallback case
            failure = ProviderError("spawn_failed")
        except RuntimeError as exc:
            text = str(exc)
            match = _EXIT.search(text)
            failure = classify(text)(returncode=int(match.group(1)) if match else None)
        raise failure


class ForkClaudeCodeClient(ClaudeCodeClient):
    """Registry-facing client; builds the isolated, scrubbed ``ForkChatClaudeCode``."""

    def get_llm(self) -> Any:
        claude_bin = os.environ.get("CLAUDE_CODE_BIN") or shutil.which("claude")
        if not claude_bin:
            raise ProviderAuthError("claude CLI not found")
        kwargs = {
            "model": self.model,
            "claude_bin": claude_bin,
            "max_retries": 0,
            "extra_args": list(EXTRA_ARGS),
            "env": scrub_env(os.environ),
        }
        for key in ("effort", "timeout"):  # max_retries is never passed through: always 0
            if self.kwargs.get(key) is not None:
                kwargs[key] = self.kwargs[key]
        return ForkChatClaudeCode(**kwargs)


def create_client(model: str, *, effort: str | None = None, **extra) -> ForkClaudeCodeClient:
    """Registry factory: ``fn(model, *, effort=None, **extra) -> BaseLLMClient``."""
    extra.pop("base_url", None)
    if effort:
        extra["effort"] = effort
    return ForkClaudeCodeClient(model, **extra)
