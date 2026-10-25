"""Run profiles for unattended analyses, as environment overrides for the CLI child (T3.5).

``lean`` is the daily default: one debate round, one risk round, at most 8 tool rounds.
``full`` is upstream's defaults (``tradingagents/default_config.py``). The child process reads
them through upstream's own ``TRADINGAGENTS_*`` env mapping, so no upstream file changes.

``child_env`` builds the whole environment of an analysis child: the parent env with API-billing
variables scrubbed (MISTAKES #21), the profile, the run attachment for the recorder, and the
unattended defaults (no update check, English output unless the owner set a language).
"""

from __future__ import annotations

import os
from collections.abc import Mapping

DEFAULT_PROFILE = "lean"

DEBATE = "TRADINGAGENTS_MAX_DEBATE_ROUNDS"
RISK = "TRADINGAGENTS_MAX_RISK_ROUNDS"
TOOLS = "TRADINGAGENTS_MAX_TOOL_ROUNDS"
LANGUAGE = "TRADINGAGENTS_OUTPUT_LANGUAGE"
NO_UPDATE_CHECK = "TRADINGAGENTS_NO_UPDATE_CHECK"
RUN_ID = "TRADINGAGENTS_RUN_ID"
RUN_TRIGGER = "TRADINGAGENTS_RUN_TRIGGER"

PROFILES: dict[str, dict[str, str]] = {
    "lean": {DEBATE: "1", RISK: "1", TOOLS: "8"},
    "full": {DEBATE: "1", RISK: "1", TOOLS: "20"},   # upstream defaults
}

# API-billing variables: any value, even empty, moves a CLI off its subscription (rule 21).
_API_VARS: tuple[str, ...] = ()
# Every ANTHROPIC_* var, the CLAUDE_CODE_USE_* provider switches (Bedrock/Vertex/...) and XAI_*.
# CLAUDE_CODE_OAUTH_TOKEN / CLAUDE_CONFIG_DIR do not match and are kept.
_API_PREFIXES = ("ANTHROPIC_", "CLAUDE_CODE_USE_", "XAI_")


def profile_env(name: str) -> dict[str, str]:
    """A copy of the env overrides for profile ``name`` (ValueError when unknown)."""
    try:
        return dict(PROFILES[name])
    except KeyError:
        raise ValueError(f"unknown profile '{name}': choose {' or '.join(PROFILES)}") from None


def child_env(base: Mapping[str, str] | None = None, *, profile: str | None = None,
              run_id: int | str | None = None, trigger: str | None = None) -> dict[str, str]:
    """The environment of one analysis child process."""
    env = {
        k: v for k, v in (os.environ if base is None else base).items()
        if k not in _API_VARS and not k.startswith(_API_PREFIXES)
    }
    if profile is not None:
        env.update(profile_env(profile))
    if run_id is not None:
        env[RUN_ID] = str(run_id)
    if trigger is not None:
        env[RUN_TRIGGER] = trigger
    env[NO_UPDATE_CHECK] = "1"
    if not env.get(LANGUAGE, "").strip():
        env[LANGUAGE] = "English"
    return env


def env_keys(profile: str, *, with_run: bool = True) -> list[str]:
    """Keys ``child_env`` sets (no values), for ``daily --dry-run``."""
    keys = {*profile_env(profile), NO_UPDATE_CHECK, LANGUAGE}
    if with_run:
        keys |= {RUN_ID, RUN_TRIGGER}
    return sorted(keys)
