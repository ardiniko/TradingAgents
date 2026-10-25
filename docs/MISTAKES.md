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
13. `grok --tools ""` and an `x_*` allowlist both leave Grok with no X search. The X fetch uses a **denylist** (`--disallowed-tools …`) plus `--max-turns`, and `--output-format streaming-json` to prove X ran (docs/probes/2026-10-25.md, DECISIONS #31).
14. Never run `grok` with `--always-approve`, `--permission-mode auto|bypassPermissions|dontAsk|acceptEdits`, or terminal/file/web/agent tools from the app. Keep the default permission mode, an empty temp cwd, and a denylist covering every non-X tool under every name variant (`run_terminal_cmd` and `run_terminal_command`, `Shell`, …).
15. `.env.example` is tracked: create `.env` by copying it, never by moving it.
16. Untrusted text (posts, news, web pages) goes into prompts as quoted data and into HTML only autoescaped.
17. Never pass an unverified tool name to `grok --tools`. An unknown name makes Grok warn "names no tool" and turn on **every** tool, including the shell. Check stderr for that warning and fail closed.
18. Live probes stay inside their stated call budget. Re-runs and experiments get a new line in the probe file and count against the budget.
19. Never write raw CLI stderr or stdout into a tracked file. Record return code + a fixed error category only (stderr can carry emails or account text; the repo is public).
20. Automated runs (daily, scan, dashboard jobs) pass every CLI option explicitly (`--analysts`, ticker, date, provider settings). The bare CLI prompts through questionary and hangs unattended.
21. A provider API-key env var that is set, even to an empty string, switches the CLI off the subscription. `XAI_API_KEY=` makes grok report "You are using XAI_API_KEY". CLI child processes always get `XAI_API_KEY`/`ANTHROPIC_API_KEY`/`ANTHROPIC_AUTH_TOKEN`/`ANTHROPIC_BASE_URL` scrubbed, and `.env` keeps unused keys commented out.
22. Builders change files only with the Edit/Write tools, never python/sed/heredoc scripts: hooks and the guard check only Edit/Write. Briefs say so explicitly, and a builder that breaks the rule reports it (it happened in T1.2 and T1.9).
23. Fallback triggers come from typed fork errors. Every provider's native rate-limit and auth errors (openai, chatgpt_auth, CLI) are mapped to `ProviderRateLimited`/`ProviderAuthError` before the fallback check; otherwise the fallback chain is dead code (advisor gate 1).
24. `factory check full|e2e|gate` can print `skipped: no code yet` and still exit 0. A skip is never green: rerun the suite directly (`uv run pytest -q …` / `-m e2e`) and record that result instead.

## Log (latest first)
### 2026-10-25 · T1.3/T2.2 merges · factory check falsely "skipped: no code yet"
- Class: environment (factory tooling, outside this repo)
- Cause: `~/.local/bin/factory` runs under `set -uo pipefail`. Its `has_code()` pipes `git ls-files … | grep -q .`. When grep exits on the first match, git can take SIGPIPE (rc 141), pipefail makes the pipeline fail, so has_code reports "no code" and the check prints a skip with exit 0. It's intermittent and depends on write timing, and it is now frequent as the file list grows.
- Fix: in this repo, verify directly with `uv run pytest` whenever a skip appears (done for T2.2/T2.4). The real fix belongs in the factory script (owner's tooling), e.g. `has_code() { [[ -n "$(git -C "$1" ls-files … 2>/dev/null | head -n1)" ]]; }`. Reported to the owner; not edited by agents.
- Prevention rule: #24.

### 2026-10-25 · T2.4 · third builder broke the Edit/Write rule
- Class: process
- Cause: the T2.4 builder appended two tests with a shell heredoc (T1.2 and T1.9 did the same). The content was verified.
- Fix: none needed for the content. Briefs already state the rule; future briefs ask the builder to self-check before committing.
- Prevention rule: #22.

### 2026-10-25 · T1.5 · Grok ran in API-key mode inside the app
- Class: environment
- Cause: the owner's `.env` was made from the old `.env.example`, whose 16 provider keys were uncommented and empty. `tradingagents/__init__.py` loads `.env`, so `XAI_API_KEY=""` reached the environment and grok switched from the grok.com login to API-key mode. `doctor` caught it ("api_key_in_use").
- Fix: commented out only the empty key lines in `.env` (no values read). T1.8 scrubs those vars from CLI child envs, and `doctor` warns when they're present.
- Prevention rule: #21.

### 2026-10-25 · T0.3 · Grok X-tool allowlist failed; one probe ran with every tool on
- Class: spec ambiguity
- Cause: the brief assumed `--tools x_keyword_search,…` would allowlist X search. X search is a backend tool and doesn't match those names. The builder also tried `--tools XSearch`; Grok treated that as "names no tool" and enabled every tool, giving a 22-turn, 616k-token run. Headless default permissions refuse calls nobody can approve, so the shell was not approved. The builder also made extra live calls beyond the ≤6 budget (about $0.9 notional, from subscription quota).
- Fix: the X fetch uses a denylist + `--max-turns 6` + streaming-json detection. T2.1 must also deny every non-X tool under both shell-name variants and fail closed on the "names no tool" warning.
- Prevention rule: #13, #14, #17, #18.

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
