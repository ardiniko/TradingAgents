"""Subscription health check behind ``tradingagents doctor``.

Reports only status words, versions, paths and dates. Raw CLI output is parsed
and discarded, never echoed (MISTAKES #19). Credential files are never opened:
the Grok expiry estimate uses ``os.stat`` on its mtime (MISTAKES #4) and ChatGPT
state comes from ``chatgpt_auth``'s own functions.
"""

import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

PROVIDERS = ("chatgpt", "claude", "grok")
GROK_LOGIN_DAYS = 7
PROBE_TIMEOUT = 20
LIVE_TIMEOUT = 90
LIVE_PROMPT = "Reply with the single word OK."
# OPENAI_API_KEY: warn only; the chatgpt provider passes its own OAuth token explicitly.
WATCHED_VARS = ("XAI_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
                "ANTHROPIC_BASE_URL", "OPENAI_API_KEY")
# CLI versions the providers were tested against (T2.1 shares these).
TESTED_CLAUDE_VERSION = "2.1.310"
TESTED_GROK_VERSION = "1.0.70"
# `claude auth status --json` on the owner's subscription login, observed 2026-10-25:
# authMethod "claude.ai", apiProvider "firstParty". `subscriptionType` is unreliable: never used.
SUBSCRIPTION_AUTH_METHODS = frozenset({"claude.ai"})
SUBSCRIPTION_API_PROVIDER = "firstParty"
_VERSION = re.compile(r"\d+(?:\.\d+)+")

# runner(argv, timeout) -> (returncode, stdout, stderr)
Runner = Callable[[Sequence[str], float], tuple[int, str, str]]


@dataclass
class Status:
    cli_path: str | None = None
    version: str | None = None
    logged_in: bool = False
    expires_at: str | None = None
    error_category: str | None = None
    live: str | None = None   # "ok" | "failed" | "skipped: <note>" | None (not requested)


def scrubbed_env(kind: str, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The child env the app itself uses for ``kind`` ("claude" | "grok"): API-billing vars removed."""
    environ = os.environ if environ is None else environ
    if kind == "claude":
        from tradingagents.fork.providers import claude_args

        return claude_args.scrub_env(environ)
    if kind == "grok":
        from tradingagents.fork.providers import grok_build

        return grok_build.isolate_env(environ)   # same isolation switches as the app's own runs
    raise ValueError(kind)


def default_runner(argv: Sequence[str], timeout: float,
                   env: Mapping[str, str] | None = None) -> tuple[int, str, str]:
    try:
        done = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL, check=False,
                              env=None if env is None else dict(env))
    except subprocess.TimeoutExpired:
        return 124, "", ""
    return done.returncode, done.stdout, done.stderr


def env_runner(kind: str) -> Runner:
    """A runner whose child gets ``scrubbed_env(kind)`` (computed per call)."""
    return lambda argv, timeout: default_runner(argv, timeout, scrubbed_env(kind))


def api_key_warnings(environ: Mapping[str, str]) -> list[dict]:
    """Names (never values) of API-billing vars present in the parent env at any value."""
    names = [n for n in WATCHED_VARS if n in environ]
    return [{"category": "api_key_in_environment", "names": names}] if names else []


def _version(runner: Runner, path: str) -> str | None:
    try:
        rc, out, _ = runner([path, "--version"], PROBE_TIMEOUT)
    except OSError:
        return None
    match = _VERSION.search(out) if rc == 0 else None
    return match.group(0) if match else None


def _missing(which: Callable[[str], str | None], name: str) -> tuple[str | None, Status | None]:
    path = which(name)
    if path:
        return path, None
    return None, Status(error_category="cli_missing")


def probe_claude(runner: Runner | None = None, which: Callable[[str], str | None] = shutil.which) -> Status:
    path, missing = _missing(which, "claude")
    if missing:
        return missing
    runner = runner or env_runner("claude")
    status = Status(cli_path=path, version=_version(runner, path))
    try:
        rc, out, _ = runner([path, "auth", "status", "--json"], PROBE_TIMEOUT)
    except OSError:
        status.error_category = "cli_error"
        return status
    if rc == 124:
        status.error_category = "timeout"
        return status
    try:
        data = json.loads(out)
    except ValueError:
        data = None
    if isinstance(data, dict) and "loggedIn" in data:
        status.logged_in = data["loggedIn"] is True
        if not status.logged_in:
            status.error_category = "not_logged_in"
        elif (data.get("apiProvider") != SUBSCRIPTION_API_PROVIDER
              or data.get("authMethod") not in SUBSCRIPTION_AUTH_METHODS):
            status.logged_in = False
            status.error_category = "not_subscription"
    else:
        status.error_category = "not_logged_in" if rc != 0 else "unparseable"
    return status


def grok_auth_path(environ: Mapping[str, str] = os.environ) -> Path:
    home = environ.get("GROK_HOME")
    return (Path(home) if home else Path.home() / ".grok") / "auth.json"


def grok_expiry(auth_path: Path, stat: Callable = os.stat) -> str | None:
    """Estimated login expiry (ISO date-time, UTC): file mtime + 7 days. Never opens the file."""
    try:
        mtime = stat(auth_path).st_mtime
    except OSError:
        return None
    return (datetime.fromtimestamp(mtime, UTC) + timedelta(days=GROK_LOGIN_DAYS)).isoformat(timespec="seconds")


def probe_grok(runner: Runner | None = None, which: Callable[[str], str | None] = shutil.which,
               environ: Mapping[str, str] = os.environ, stat: Callable = os.stat,
               now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> Status:
    path, missing = _missing(which, "grok")
    if missing:
        return missing
    runner = runner or env_runner("grok")
    status = Status(cli_path=path, version=_version(runner, path))
    try:
        rc, out, err = runner([path, "models"], PROBE_TIMEOUT)   # the header goes to stderr
    except OSError:
        status.error_category = "cli_error"
        return status
    if rc == 124:
        status.error_category = "timeout"
        return status
    status.logged_in = rc == 0 and "You are logged in with grok.com" in out + err   # matched, never echoed
    if status.logged_in:
        status.expires_at = grok_expiry(grok_auth_path(environ), stat)
        if status.expires_at and datetime.fromisoformat(status.expires_at) <= now():
            status.logged_in = False
            status.error_category = "expired"
    else:
        # XAI_API_KEY in the environment makes grok bill the API instead of the subscription.
        status.error_category = "api_key_in_use" if "XAI_API_KEY" in out + err else "not_logged_in"
    return status


def probe_chatgpt(signed_in: Callable[[], str | None] | None = None,
                  token: Callable[[], str] | None = None) -> Status:
    """Token present (``signed_in_as``) and renewable/usable (``access_token``). No CLI involved."""
    from tradingagents.llm_clients import chatgpt_auth

    signed_in = signed_in or chatgpt_auth.signed_in_as
    token = token or chatgpt_auth.access_token
    status = Status()
    if not signed_in():
        status.error_category = "not_logged_in"
        return status
    status.logged_in = True
    try:
        token()
    except chatgpt_auth.ChatGPTUnreachable:
        status.error_category = "unreachable"
    except chatgpt_auth.ChatGPTAuthError:
        status.logged_in = False
        status.error_category = "refresh_failed"
    return status


# --- live checks ---------------------------------------------------------------------

def _registry_live(provider: str, model: str) -> Callable[[], None]:
    def call() -> None:
        from tradingagents.fork.providers import registry

        registry.create_registered_client(provider, model).get_llm().invoke(LIVE_PROMPT)

    return call


def live_checks(statuses: dict[str, Status], runner: Runner | None = None,
                calls: Mapping[str, Callable[[], None]] | None = None) -> None:
    """One cheap call per logged-in provider; sets ``Status.live`` and never leaks error text."""
    calls = dict(calls or {})
    from tradingagents.fork.roles import DEFAULT_ROLE_MAP, GROK_MODEL

    calls.setdefault("chatgpt", _registry_live("chatgpt", DEFAULT_ROLE_MAP["market_analyst"].model))
    calls.setdefault("claude", _registry_live("claude_code", "haiku"))
    calls.setdefault("grok", _registry_live("grok_build", GROK_MODEL))   # the app's real argv
    for name, status in statuses.items():
        if not status.logged_in:
            status.live = "skipped: not logged in"
            continue
        try:
            calls[name]()
            status.live = "ok"
        except NotImplementedError:
            status.live = "skipped: client not installed"
        except Exception as exc:   # category only; never the message
            status.live = "failed"
            status.error_category = status.error_category or getattr(exc, "category", None) or "live_failed"


# --- report --------------------------------------------------------------------------

def version_warnings(statuses: Mapping[str, Status]) -> list[dict]:
    """Name and found version (never other text) of CLIs that differ from the tested version."""
    tested = {"claude": TESTED_CLAUDE_VERSION, "grok": TESTED_GROK_VERSION}
    return [{"category": "untested_cli_version", "name": name, "version": status.version or "unknown"}
            for name, want in tested.items()
            if (status := statuses.get(name)) and status.cli_path and status.version != want]


def reauth_warnings(grok: Status | None, auth_path: Path, stat: Callable = os.stat) -> list[dict]:
    """``grok_reauth_recommended`` while the refresh marker stands (T2.11).

    The marker is removed once grok reports logged in AND the real auth file's mtime is newer
    than the marker time (a fresh login happened). Only ``stat`` is used; no file is opened
    except the marker (our own timestamp file)."""
    from tradingagents.fork.providers import grok_build

    marker = grok_build.refresh_marker()
    try:
        first = marker.read_text(encoding="utf-8").splitlines()[0].strip()
        since = datetime.fromisoformat(first)
        since = since if since.tzinfo else since.replace(tzinfo=UTC)
    except (OSError, IndexError, ValueError):
        if not marker.exists():
            return []
        since = datetime.fromtimestamp(marker.stat().st_mtime, UTC)
    if grok is not None and grok.logged_in:
        try:
            if stat(auth_path).st_mtime > since.timestamp():
                marker.unlink(missing_ok=True)
                return []
        except OSError:
            pass
    return [{"category": "grok_reauth_recommended", "since": since.isoformat(timespec="seconds"),
             "action": "run `grok login`"}]


def is_ok(status: Status) -> bool:
    return status.logged_in and status.error_category is None and status.live != "failed"


def collect(live: bool = False, runner: Runner | None = None,
            which: Callable[[str], str | None] = shutil.which, environ: Mapping[str, str] = os.environ,
            stat: Callable = os.stat, chatgpt: Callable[[], Status] | None = None,
            live_calls: Mapping[str, Callable[[], None]] | None = None) -> dict:
    statuses = {
        "chatgpt": (chatgpt or probe_chatgpt)(),
        "claude": probe_claude(runner, which),
        "grok": probe_grok(runner, which, environ, stat),
    }
    if live:
        live_checks(statuses, runner, live_calls)
    report = {"subscriptions": {}, "ok": all(is_ok(s) for s in statuses.values()),
              "warnings": api_key_warnings(environ) + version_warnings(statuses)
              + reauth_warnings(statuses["grok"], grok_auth_path(environ), stat)}
    for name, status in statuses.items():
        row = asdict(status)
        if not live:
            row.pop("live")
        report["subscriptions"][name] = row
    return report


def render(report: dict) -> str:
    lines = []
    for name, row in report["subscriptions"].items():
        state = "OK" if row["logged_in"] and not row["error_category"] else "PROBLEM"
        lines.append(f"{name}: {state}")
        if name != "chatgpt":
            lines.append(f"  cli: {row['cli_path'] or 'not found'}  version: {row['version'] or 'unknown'}")
        lines.append(f"  logged in: {'yes' if row['logged_in'] else 'no'}")
        if row["expires_at"]:
            lines.append(f"  estimated expiry: {row['expires_at']}")
        if row["error_category"]:
            lines.append(f"  issue: {row['error_category']}")
        if row.get("live"):
            lines.append(f"  live: {row['live']}")
    for warning in report.get("warnings", []):
        if warning["category"] == "untested_cli_version":
            lines.append(f"warning: untested_cli_version: {warning['name']} {warning['version']}")
            continue
        if warning["category"] == "grok_reauth_recommended":
            lines.append(f"warning: grok_reauth_recommended: run `grok login` "
                         f"(token refreshed in isolation at {warning['since']})")
            continue
        lines.append(f"warning: {warning['category']}: {', '.join(warning['names'])} set in the "
                     "environment (ignored by the CLI providers; unset it)")
    lines.append("overall: " + ("OK" if report["ok"] else "PROBLEMS"))
    return "\n".join(lines)
