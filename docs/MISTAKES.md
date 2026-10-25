# MISTAKES — TradingAgents (ardiniko fork)
_Read the rules before every phase. Every 3-strike failure and every escaped bug adds an entry and, where possible, a rule._

## Prevention rules (short, imperative, checkable)
1. Never run `ruff format` on upstream files. Only import sorting and safe lint fixes run per edit (`scripts/ruff-file.sh`).
2. Run every `claude -p` with the isolation flags: `--tools "" --setting-sources "" --strict-mcp-config --disable-slash-commands --exclude-dynamic-system-prompt-sections --no-session-persistence`, a role `--system-prompt`, and a temp cwd. Without them, user hooks, CLAUDE.md and skills load (28k tokens per call, and factory hooks fire inside the call).
3. Tests never execute the real `claude`, `grok` or `codex`, and never open sockets. Use the fakes in `tests/fork/fakes/bin`. Live checks are `-m integration` only and never run in hooks.
4. Never use the Claude Agent SDK on a subscription login. Never read, copy, log or proxy any OAuth token (Claude, ChatGPT, Grok, Codex). Use only the unmodified `claude`/`grok` binaries and upstream's own ChatGPT login.
5. Never create or edit `.github/workflows` (factory guard; Actions are disabled on the fork).
6. Never point factory `version` at `tradingagents/__init__.py` (`factory bump` overwrites the file). The fork version is `FORK_VERSION`.
7. Never fetch upstream tags (fork tags v0.N.0 would collide). `remote.upstream.tagOpt` is `--no-tags`.
8. Any live-only data (X, StockTwits, ApeWisdom, trending) must check `dataflows/date_window.is_historical()` and be withheld for past dates.
9. Keep dev tools in `[dependency-groups] dev`. `uv sync` is exact and uninstalls anything else.
10. Upstream files change only at the seams listed in ARCHITECTURE. New code goes to `tradingagents/fork/`, `tests/fork/`, `tests/e2e/`, `scripts/`.
11. The repo is public. Never commit `.env`, a watchlist, reports, `decisions.db`, digests, X payloads or probe output containing tokens/personal data.
12. Never map a tool-using role (market/news/fundamentals analysts) to a CLI provider; the config must reject it.
13. `grok --tools ""` also disables the X search tools. The X sentiment fetch needs the explicit allowlist measured in docs/probes.
14. Never run `grok` with `--always-approve`, terminal tools or file tools from the app.
15. `.env.example` is tracked: create `.env` by copying it, never by moving it.
16. Untrusted text (posts, news, web pages) goes into prompts as quoted data and into HTML only autoescaped.

## Log (latest first)
### 2026-10-25 · kickoff · `.env.example` disappeared from the working tree
- Class: environment
- Cause: during setup, `.env.example` was moved (not copied) to `.env` while adding the FRED key. The SEC/FRED lines also stayed commented, so they would not load.
- Fix: recreated `.env.example` from git; uncommented the two lines in `.env` without reading their values.
- Prevention rule: #15. `factory preflight` also flags a missing or empty `.env`.

### 2026-10-25 · kickoff · fast check ran ruff on non-Python files
- Class: environment
- Cause: the factory fast hook passes every edited file to `checks.format`/`lint`, and ruff parses `.env.example` or shell scripts as Python.
- Fix: `scripts/ruff-file.sh` skips non-`.py` files.
- Prevention rule: #1 (fast checks go through the wrapper scripts only).
