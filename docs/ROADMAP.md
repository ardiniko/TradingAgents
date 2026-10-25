# ROADMAP — TradingAgents (ardiniko fork)
Overall: 100% of planned phases · ETA: ~36h agent time (≈5 overnight runs) · Current phase: none active (Phases 0–6 released v0.1.0–v0.7.0; only owner items T6.1–T6.3 and the "Later" nice-to-haves remain)

Legend: `[ ]` todo · `[~]` in progress · `[x]` done · `[!]` blocked after 3 strikes (see MISTAKES) · `[?]` needs owner input
Task line format (keep it on one line so tooling can parse it):
`- [ ] T<phase>.<n> <title> · slice <A|B|C…> · owns: <files/globs> · deps: <task ids|—> · ETA <time> · attempts 0`
followed by indented `Accept:` lines (each becomes a test).
Tasks with the same slice letter in a wave never share files; shared files (pyproject.toml, uv.lock, factory.py, graph/*.py, fork/cli.py, fork/daily.py) belong to one task per wave.
All new code lives under `tradingagents/fork/`, `tests/fork/`, `tests/e2e/`, `scripts/`. Upstream files are touched only at the seams listed in ARCHITECTURE.

## Phase 0 — Baseline & offline harness · branch phase/0-baseline · ETA 3h · status: done
Milestone: the suite stays green under uv, an offline E2E drives one full analysis, real subscription CLIs can never run in tests, and live probe numbers are recorded.
Gate: full suite green · `-m e2e` green · advisor sign-off → merge to develop, tag v0.1.0
- [x] T0.1 PATH sandbox + fake subscription CLIs · slice A · owns: tests/fork/__init__.py, tests/fork/sandbox.py, tests/fork/fakes/**, tests/fork/test_sandbox.py, tests/conftest.py (one line) · deps: — · ETA 45m · attempts 0
  - Accept: in every non-integration test, `shutil.which()` for `claude`, `grok` and `codex` resolves into `tests/fork/fakes/bin`, and a subprocess call to a real binary path (e.g. `~/.local/bin/claude`) raises `RealCLIBlocked`.
  - Accept: the fake `claude` and fake `grok` replay canned JSON chosen by env `FAKE_CLI_SCRIPT`. They append argv + stdin to `$FAKE_CLI_LOG`. With `--json-schema` they return `structured_output` (claude) / JSON `text` (grok), in the shapes measured on 2026-10-25 (see DECISIONS #9).
  - Accept: the full suite still passes (≥1361 passed, 0 failed), and `tests/conftest.py` changes by exactly one line.
- [x] T0.2 Offline E2E of one analysis run · slice B · owns: tests/e2e/**, pyproject.toml ([tool.pytest] markers/addopts only) · deps: — · ETA 1h30 · attempts 0
  - Accept: `uv run pytest -m e2e` runs the real CLI entry (`tradingagents --ticker AAPL --date 2026-10-01 --save --no-show`) through the full upstream graph. It uses a scripted tool-calling fake chat model and recorded vendor fixtures under `tests/e2e/fixtures/`, and opens no sockets (the existing `_no_network` fixture stays active).
  - Accept: it asserts the report tree, `complete_report.html` and a parsed final rating exist under a tmp results dir.
  - Accept: an `e2e` marker is registered. The default run excludes it (`-m "not integration and not e2e"`). The e2e run takes < 60s.
- [x] T0.3 Subscription probe script + recorded numbers · slice C · owns: scripts/probe_subscriptions.py, tests/fork/test_probe_parse.py, docs/probes/** · deps: — · ETA 45m · attempts 0
  - Accept: `uv run python scripts/probe_subscriptions.py` (no flag) prints the planned argv only. Its JSON parsers for `claude -p` and `grok -p` output are unit-tested on recorded samples.
  - Accept: `--live` makes ≤6 cheap calls:
    - isolated `claude -p` with haiku, plain and with `--json-schema`;
    - `grok -p --tools ""`;
    - `grok -p --tools x_keyword_search,x_semantic_search,x_thread_fetch` asking for the count of $NVDA posts in the last 24h;
    - one tiny `chatgpt` call.
  - Accept: `--live` writes `docs/probes/<date>.md` with argv, wall ms, tokens, and whether the X tools actually ran (from grok JSON). No tokens or credentials appear in the file.
  - Accept: the live run is executed once by the builder (a few cents of subscription quota), and its findings decide the X allowlist used in T2.1.
- [x] T0.4 FORK.md entry point · slice D · owns: FORK.md · deps: — · ETA 20m · attempts 0
  - Accept: FORK.md covers the fork's purpose, the three subscription logins (`claude` login, `grok login`, `tradingagents login chatgpt`), "subscriptions only, never API keys or token proxies", the upstream sync policy, and links to docs/. README.md is not modified.
- [x] T0.5 Gate fix: probe script safe to rerun · slice A · owns: scripts/probe_subscriptions.py, tests/fork/test_probe_parse.py · deps: T0.3 · ETA 30m · attempts 0
  - Accept: the `grok-x-allowlist` call is removed from the plan (its 2026-10-25 result stays recorded in the md).
  - Accept: `X_DENYLIST` = the exact T2.1 list, including both `run_terminal_cmd` and `run_terminal_command`, `open_page*`, `scheduler_*`, `spawn_subagent`, `use_tool`, `search_tool`, `image_*`, `*_to_video` (exact names taken from the grok tool listing in DECISIONS #9). A unit test asserts the list.
  - Accept: `run_cli` aborts (no further calls) if stderr contains "names no tool". A unit test covers it.
  - Accept: `--live` refuses to write when `docs/probes/<date>.md` already exists (exit 2, message), unless `--suffix` is given. A unit test covers it.
  - Accept: no raw stderr reaches any written file. Errors are recorded as return code + category `auth|rate_limit|timeout|other`. A unit test feeds stderr with an email/token-like string and asserts it is absent from the output.
- [x] T0.6 Gate fix: close sandbox bypasses + measured grok fake shape · slice B · owns: tests/fork/sandbox.py, tests/fork/test_sandbox.py, tests/fork/fakes/** · deps: T0.1 · ETA 45m · attempts 0
  - Accept: `check_command` inspects every argv element and every shell token (`sh -c`, `bash -lc`, `env claude`, `cd x && ~/.local/bin/claude`, `shell=True` strings) whose basename is in `CLI_NAMES`. It resolves bare names with `shutil.which(name, path=<env PATH passed to Popen, else os.environ>)`. One test per bypass.
  - Accept: `os.execv*`/`os.execl*`, `os.spawn*`, `os.posix_spawn`/`os.posix_spawnp` and `pty.spawn` are guarded the same way, with tests.
  - Accept: `install()` also points `CLAUDE_CONFIG_DIR` (and `GROK_HOME`/the grok home env var, if the Grok docs in ~/.grok/docs name one) at a per-test tmp dir, so even a bypass hits a binary with no login.
  - Accept: the grok fake fixtures' `usage` has all 6 measured keys (`input_tokens`, `output_tokens`, `reasoning_tokens`, `total_tokens`, `cache_read_input_tokens`, `cache_creation_input_tokens`), and the shape test asserts all 6. Grok/codex error fixtures carry `"_unmeasured": true`.
  - Accept: the full suite and e2e stay green.

## Phase 1 — Subscription providers & role map · branch phase/1-subscriptions · ETA 6.5h · status: done
Milestone: one analysis runs on ChatGPT + Claude + Grok subscriptions with a per-role map, capability checks, fallback and usage accounting.
Gate: full + e2e green · one live smoke run recorded (T1.7) · advisor sign-off (auth-adjacent) → tag v0.2.0
- [x] T1.1 Cherry-pick upstream PR #1564 (claude_code provider) unchanged · slice A · owns: every file PR #1564 touches (tradingagents/llm_clients/*claude_code*, tradingagents/llm_clients/factory.py, its tests) · deps: T0.1 · ETA 45m · attempts 0
  - Accept: `git fetch upstream pull/1564/head:upstream/pr-1564`, then cherry-pick its commits with no content changes beyond conflict resolution (listed in the commit message). Record the head SHA in the commit message.
  - Accept: the PR's own tests pass inside the PATH sandbox (fake claude), and the full suite is green.
- [x] T1.2 Role map, `llm_for(role)` seam, capability validation, fork provider registry · slice A · owns: tradingagents/fork/__init__.py, tradingagents/fork/roles.py, tradingagents/fork/config.py, tradingagents/fork/errors.py, tradingagents/fork/providers/registry.py, tradingagents/llm_clients/factory.py (one hook line), tradingagents/graph/setup.py, tradingagents/graph/trading_graph.py, tests/fork/test_roles.py · deps: T1.1 · ETA 1h30 · attempts 0
  - Accept: with no `fork` key in config, LLM construction and graph wiring match upstream exactly (existing tier tests untouched and green).
  - Accept: `config["fork"]["roles"]` maps every role in ARCHITECTURE's role table to `{provider, model, effort?, fallback[]}`. Env `TRADINGAGENTS_ROLE_<ROLE>=provider:model[:effort]` overrides it.
  - Accept: mapping the market, news or fundamentals analyst to `claude_code` or `grok_build` raises `RoleCapabilityError` at graph construction, naming the role.
  - Accept: the default fork role map equals the ARCHITECTURE table. ChatGPT model ids are validated against the provider's model list (mocked in tests). The actual ids are recorded in DECISIONS.
- [x] T1.3 claude_code isolation args + error mapping · slice B · owns: tradingagents/fork/providers/claude_args.py, tradingagents/llm_clients/claude_code_client.py (seam only, ≤6 lines), tests/fork/test_claude_isolation.py · deps: T1.2 · ETA 45m · attempts 0
  - Accept: a unit test asserts the exact argv for plain and `--json-schema` calls:
    - it includes `-p`, `--tools ""`, `--setting-sources ""`, `--strict-mcp-config`, `--disable-slash-commands`, `--exclude-dynamic-system-prompt-sections`, `--no-session-persistence`, `--output-format json`, `--system-prompt <role prompt>`, `--model <alias>`, and optionally `--effort`;
    - cwd is a fresh temp dir;
    - env drops `CLAUDECODE` and `CLAUDE_CODE_*` session vars but keeps `HOME`/`PATH`;
    - the prompt goes via stdin.
  - Accept: PR #1564 has no extension point (argv is hard-coded in `ChatClaudeCode._run`, env inherited; T1.1 report). The only PR-file edit allowed is a seam of ≤6 added lines: an `extra_args: list[str]` field appended to the command, plus an `env: dict | None` field passed to `subprocess.run` (None = inherit, so upstream behaviour is unchanged). Everything else lives in `fork/providers/claude_args.py`. A diff test pins the seam size (DECISIONS #36).
  - Accept: the PR's `RuntimeError` messages (which embed stderr/stdout tails) never reach logs or tracked files unfiltered. The fork wrapper maps them to typed errors carrying return code + category only (MISTAKES #19). A missing binary (`OSError`/`RuntimeError` from the lookup) → `ProviderAuthError("claude CLI not found")`.
  - Accept: `claude -p` JSON errors map to typed errors: `is_error` with a rate-limit text/subtype → `ProviderRateLimited`, not logged in → `ProviderAuthError`, anything else → `ProviderError`.
  - Accept: an `-m integration` test makes one live haiku call and asserts ≤2k cache-creation tokens.
- [x] T1.4 grok_build provider (text + JSON schema, no tools) · slice C · owns: tradingagents/fork/providers/grok_build.py, tradingagents/fork/providers/__init__.py, tests/fork/test_grok_build.py · deps: T1.2 · ETA 1h30 · attempts 0
  - Accept: the LangChain `BaseChatModel` supports:
    - `invoke` returning text;
    - `with_structured_output(PydanticModel)` via `--json-schema`, parsing `structured_output` or else JSON `text`, and raising `ProviderError` when the output is invalid.
  - Accept: `bind_tools` raises `NotImplementedError("grok_build has no tool calling; map tool roles to chatgpt")`.
  - Accept: argv is `grok -p --output-format json --tools "" -m <model> [--effort e]`:
    - run from a temp dir;
    - long prompts go through `--prompt-file`;
    - never `--always-approve`, file tools or terminal tools;
    - timeout configurable (default 180s).
  - Accept: system/human/AI turns are rendered into one prompt deterministically (snapshot test).
  - Accept: exit codes and error JSON map to `ProviderAuthError` (expired login), `ProviderRateLimited` or `ProviderError`.
- [x] T1.5 Fork CLI group + `tradingagents doctor` · slice D · owns: tradingagents/fork/cli.py, tradingagents/fork/doctor.py, cli/main.py (one add_typer line), tests/fork/test_doctor.py · deps: T1.2 · ETA 1h · attempts 0
  - Accept: `tradingagents doctor` prints, for each subscription:
    - the CLI path + version;
    - logged in yes/no (claude: `claude auth status`; grok: `grok models` header; chatgpt: token file present + refresh possible);
    - the estimated Grok expiry = `~/.grok/auth.json` mtime + 7 days, using `os.stat` only. The file is never opened (MISTAKES #4).
  - Accept: `doctor` exits 0 when all are OK, else 1. A test asserts the output contains no token-like strings.
  - Accept: `--json` gives machine output for the dashboard. `--live` makes one cheap call per provider.
- [x] T1.6 Fallback chain + per-role usage accounting · slice E · owns: tradingagents/fork/fallback.py, tradingagents/fork/usage.py, tradingagents/fork/roles.py, tradingagents/fork/providers/registry.py, tradingagents/graph/trading_graph.py (small hooks), tests/fork/test_fallback.py, tests/fork/test_usage.py, tests/e2e/test_role_map_e2e.py · deps: T1.2, T1.3, T1.4 · ETA 1h30 · attempts 0
  - Accept: the registry's `claude_code` entry builds the fork client (`fork.providers.claude_args.create_client`, lazy import) rather than the plain PR client, so every fork Claude call gets the isolation flags and typed errors (T1.3 follow-up).
  - Accept: the checkpoint run signature includes the resolved fork role map, even when the fork is enabled only by `TRADINGAGENTS_FORK=1`, so a resume never mixes role maps (T1.2 follow-up).
  - Accept: a role wrapper retries along its fallback chain on `ProviderRateLimited`/`ProviderAuthError`. It only falls back to providers capable of that role, and logs `fallback_from`.
  - Accept: per-role calls, input/output tokens (claude/grok JSON usage, OpenAI usage) and wall ms are written to `<results>/<ticker>/<date>/fork_usage.json`.
  - Accept: an offline E2E with the default fork role map (fake chatgpt model + fake claude/grok CLIs) passes, and its usage file lists roles on all three providers.
- [x] T1.8 Subscription-only env guard for the CLI providers · slice F · owns: tradingagents/fork/providers/claude_args.py, tradingagents/fork/providers/grok_build.py, tradingagents/fork/doctor.py, tests/fork/test_subscription_env.py · deps: T1.3, T1.4, T1.5 · ETA 45m · attempts 0
  - Accept: the grok child env never contains `XAI_API_KEY` (even an empty value switches grok to API-key mode; measured 2026-10-25). The claude child env never contains `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` or `ANTHROPIC_BASE_URL`. `CLAUDE_CODE_OAUTH_TOKEN`, `HOME`, `PATH`, `CLAUDE_CONFIG_DIR` and `GROK_HOME` are kept. A test sets each scrubbed var (empty and non-empty) and asserts it is absent from the env passed to subprocess.
  - Accept: `doctor` runs its claude/grok probes with the same scrubbed env, so it reports the subscription state the app will actually use. It also warns `api_key_in_environment` (without the value) when any of those vars is set in the parent env, at any value.
  - Accept: `doctor --live` uses the chatgpt quick model from the default role map (`gpt-6-luna`, DECISIONS #37) instead of the unverified `gpt-5-mini`.
  - Accept: the full suite + e2e stay green.
- [x] T1.9 Fork usage on the CLI path (stream_run) · slice G · owns: cli/run.py (one small hook), tradingagents/graph/trading_graph.py (only if the hook belongs there), tests/fork/test_cli_usage.py · deps: T1.6 · ETA 30m · attempts 0
  - Accept: a CLI run (`tradingagents --ticker … --date … --save --no-show --analysts …`, which goes through `stream_run`, not `propagate`) with the fork on writes `<results>/<ticker>/<date>/fork_usage.json`, same content shape as the propagate path. With the fork off, no file is written and CLI behaviour is unchanged (existing CLI tests green). Tested offline with the e2e fakes.
- [x] T1.7 Live smoke: one real analysis on the three subscriptions · slice F · owns: tests/integration/test_live_smoke.py, docs/probes/** · deps: T1.3, T1.4, T1.5, T1.6, T1.8, T1.9 · ETA 30m · attempts 0
  - Accept: `uv run pytest -m integration tests/integration/test_live_smoke.py` runs one US ticker for the last trading day with the default role map. It records wall time, calls per provider and Claude tokens to `docs/probes/<date>-smoke.md`.
  - Accept: the doctor `--live` check runs first. If a login is missing, the test is skipped and the item is marked `[?]` for the owner.
- [x] T1.10 Gate fix: ChatGPT errors trigger fallback · slice A · owns: tradingagents/fork/fallback.py, tests/fork/test_fallback_chatgpt.py · deps: T1.6 · ETA 45m · attempts 0
  - Accept: `_Chain.invoke` converts the ChatGPT client's errors to typed fork errors before the `FALLBACK_ON` check, using lazy isinstance on `openai.RateLimitError` (→ `ProviderRateLimited`), `openai.AuthenticationError`/`PermissionDeniedError` and `chatgpt_auth.ChatGPTAuthError` (→ `ProviderAuthError`). Only the category is logged, and the typed error is raised `from None` with `__context__` cleared, so raw text never travels.
  - Accept: an offline test where a fake ChatGPT 429 on a ChatGPT-primary role (e.g. research_manager → fallback claude_code opus) ends with `fallback_from: chatgpt` in fork_usage.json. Other openai errors (400, validation) still propagate unchanged.
- [x] T1.11 Gate fix: doctor tells subscription from API-billed login · slice B · owns: tradingagents/fork/doctor.py, tests/fork/test_doctor_subscription.py, tests/fork/fakes/fixtures/claude_auth_*.json · deps: T1.8 · ETA 45m · attempts 1
  - Accept: `probe_claude` reads `claude auth status` JSON and accepts only `apiProvider == "firstParty"` with an `authMethod` in the set observed on the owner's subscription login. Capture that set from one real run, redacted to keys plus the authMethod/apiProvider values (no email/org) and stored as a fixture. Anything else → `logged_in=false, error_category="not_subscription"`. `subscriptionType` is not used, because it is known to be unreliable.
  - Accept: the Grok live check goes through `_registry_live("grok_build", GROK_MODEL)` (the app's real argv: `--prompt-file`, `--output-format json`, `--tools ""`, empty temp cwd, scrubbed env, fail-closed on "names no tool"), not a bare `-p` from the caller's cwd.
  - Accept: doctor reports the CLI versions and warns `untested_cli_version` when `claude`/`grok` differ from the versions tested in DECISIONS (claude 2.1.310, grok 1.0.70; a constant in doctor.py).
- [x] T1.12 Gate fix: CLI provider hardening · slice C · owns: tradingagents/fork/providers/claude_args.py, tradingagents/fork/providers/grok_build.py, tests/fork/test_provider_hardening.py · deps: T1.8 · ETA 45m · attempts 0
  - Accept: in claude_args, only `FileNotFoundError` maps to `ProviderAuthError("not_installed")`. Any other `OSError` (E2BIG, PermissionError) → `ProviderError("spawn_failed")`, which does not trigger fallback. Tests cover both.
  - Accept: `max_retries` is removed from the claude_args passthrough (fork always uses 0). A test asserts an extra `max_retries` kwarg is ignored or rejected.
  - Accept: grok's `scrub_env` drops every `XAI_*` var, not just `XAI_API_KEY`. A test covers it.
  - Accept: every typed error raised from a CLI failure has both `__cause__` and `__context__` free of raw CLI output (raise with `from None`, then clear `__context__`, e.g. by raising outside the except block). A test walks the chain.
  - Accept: probe (docs only, no model calls) whether grok loads user-level `~/.grok` config, MCP servers, hooks or instructions in headless mode, and whether a flag or env disables that without losing the login. Record the finding in the task report. If a safe switch exists, use it in the argv with a test; if not, note the residual risk.
- [x] T1.13 Gate fix: live smoke passes for real · slice D · owns: tests/integration/test_live_smoke.py, docs/probes/** · deps: T1.10, T1.11, T1.12 · ETA 20m · attempts 0
  - Accept: after T1.10–T1.12 merge, `uv run pytest -m integration tests/integration/test_live_smoke.py -v` passes live once (green, not skipped). The raw pytest summary + fork_usage totals are saved to `docs/probes/2026-10-25-smoke-verified.md`, with no secrets. One live run; at most one rerun for an environment cause, recorded.

## Phase 2 — X sentiment & trend discovery · branch phase/2-sentiment · ETA 6.5h · status: done (v0.3.0)
Milestone: the sentiment analyst sees Grok X sentiment plus free retail data, degrades cleanly, respects look-ahead, picks analysts per asset class, and the `scan` command works.
Gate: full + e2e green · tester runs `scan` + one live analysis and checks the report sections · advisor sign-off → tag v0.3.0
- [x] T2.1 X sentiment fetch via Grok · slice A · owns: tradingagents/fork/sentiment/__init__.py, tradingagents/fork/sentiment/x_grok.py, tradingagents/fork/sentiment/schemas.py, tests/fork/test_x_grok.py · deps: T1.4, T0.3 · ETA 1h30 · attempts 0
  - Accept: the argv is `grok --prompt-file <tmp> --output-format streaming-json --max-turns 6 --disallowed-tools <every non-X tool>`, with the default permission mode and an empty temp cwd (MISTAKES #13, #14, #17; `-p` can't be combined with `--prompt-file`, T1.4).
  - Accept (fail-open guard, advisor gate 1): a denylist fails open when a grok update adds a tool. So the X fetch runs only when `grok --version` equals the version tested for this denylist (constant shared with doctor); any other version → `unavailable: untested_cli_version` (degraded), no call. Before trying a denylist, re-probe the allowlist forms once (≤2 live calls) to check whether any `--tools` value now keeps X search; prefer an allowlist if one works.
    - The denylist covers both `run_terminal_cmd` and `run_terminal_command`, plus write, search_replace, read_file, list_dir, grep, glob, web_search, web_fetch, open_page*, Agent/spawn_subagent, scheduler_*, workflow, monitor, use_tool, search_tool, image_* and *_to_video.
    - A unit test asserts the exact argv. Stderr containing "names no tool" → `ProviderError` (fail closed).
    - An `-m integration` test checks the live tool list under this argv contains no shell or file tool.
    - X ran only if the stream shows a completed `x_*` tool call. Otherwise the result is `unavailable: x_not_run`.
    - Timeout 300s. Budget ≈50s and ≈38k Grok tokens per fetch, at most one fetch per (symbol, date).
  - Accept: `fetch_x_sentiment(symbol, trade_date)` calls Grok with that argv and a JSON schema:
    - `score` −1..1, `post_volume_trend`, `themes[]`;
    - `notable_posts[{url, author, ts, text≤280}]`;
    - `warnings[]` (pump/bot/coordinated).
  - Accept: the result is validated and cached per (symbol, date) under `<fork home>/x_cache/`.
  - Accept: `is_historical(trade_date)` → returns the `withheld` sentinel without calling grok.
  - Accept: auth, rate-limit or timeout errors → return the `unavailable` sentinel with a reason; never raise into the graph.
  - Accept: posts are wrapped as quoted data in the downstream prompt (test asserts the delimiter is present and instruction-like text inside is not executed as a prompt section).
- [x] T2.2 Free retail sources: ApeWisdom + StockTwits + Reddit RSS + cashtag mapping · slice B · owns: tradingagents/fork/sentiment/apewisdom.py, tradingagents/fork/sentiment/retail.py, tradingagents/fork/sentiment/symbols.py, tests/fork/test_retail.py, tests/fork/test_symbols_cashtag.py · deps: T0.1 · ETA 1h30 · attempts 0
  - Accept: the ApeWisdom client (`all-stocks`/`all-crypto` filters, rank, mentions, mentions_24h_ago, upvotes) has a 10s timeout and 1 retry, and returns the `unavailable` sentinel on failure. It is live-only (`withheld` for historical dates).
  - Accept: `retail.collect(symbol, date)` combines the upstream StockTwits and Reddit vendors (imported, not copied) with ApeWisdom into one dated summary.
  - Accept: `symbols.cashtag()` is table-tested: AAPL→$AAPL, BTC-USD→$BTC, ETH-USD→$ETH, SPY→$SPY, VOD.L→None unless mapped in config.
- [x] T2.3 Sentiment analyst hook + degraded flags · slice A · owns: tradingagents/agents/analysts/sentiment_analyst.py (one hook), tradingagents/fork/sentiment/collect.py, tests/fork/test_sentiment_hook.py, tests/e2e/test_sentiment_e2e.py · deps: T2.1, T2.2 · ETA 1h15 · attempts 0
  - Accept: with the fork enabled, the sentiment prompt carries X + retail blocks with source and timestamps. Without fork config, the upstream prompt is byte-identical (snapshot test).
  - Accept: if Grok is unavailable, the run completes, the state has `degraded: ["grok_unavailable"]`, and the sentiment report states it.
  - Accept: for a historical date, the report states that live social data was withheld.
- [x] T2.4 Analysts chosen per asset class · slice C · owns: tradingagents/fork/asset_class.py, tradingagents/fork/roles.py, tests/fork/test_asset_class.py, tests/e2e/test_crypto_e2e.py · deps: T1.2 · ETA 1h · attempts 0
  - Accept: `classify()` → `us_equity|us_etf|crypto|non_us_equity`, from the Yahoo quoteType/suffix (fixture-tested) and cached.
  - Accept: crypto gets analysts [market, sentiment, news]; the others get all four. A config override is possible.
  - Accept: an offline E2E for BTC-USD runs without the fundamentals analyst and benchmarks against BTC-USD.
- [x] T2.5 `tradingagents scan` + run lock · slice D · owns: tradingagents/fork/scan.py, tradingagents/fork/lock.py, tradingagents/fork/cli.py, tests/fork/test_scan.py, tests/fork/test_lock.py · deps: T2.1, T2.2 · ETA 1h30 · attempts 0
  - Accept: the scan merges ApeWisdom top (stocks + crypto) and StockTwits trending, plus one Grok X-buzz call (trending cashtags + narratives, JSON schema) when available. It ranks by normalised mention delta and writes JSON + markdown to `<fork home>/scans/`. `--top N` defaults to 15.
  - Accept: with Grok down, a scan is still produced with `degraded: true`.
  - Accept: `--analyze-top K` runs analyses sequentially for the top K symbols not in the watchlist.
  - Accept: the global file lock `<fork home>/run.lock` (fcntl) makes a second holder fail fast with `AlreadyRunning`.
- [x] T2.6 Phase 1 should-fixes: doctor grok probes isolated + ChatGPT retries pinned · slice E · owns: tradingagents/fork/doctor.py, tradingagents/fork/providers/registry.py, tests/fork/test_phase1_followups.py · deps: — · ETA 30m · attempts 0
  - Accept: `doctor.scrubbed_env("grok")` returns `grok_build.isolate_env(environ)`, so the `--version`/`models` probes run with the same isolated env as the app (advisor gate 1 round 2). Test asserts the GROK_* isolation switches are present in the probe env.
  - Accept: the fork-built ChatGPT client (registry `chatgpt` factory) has its SDK `max_retries` pinned to 0 when the fork is on, so a 429 reaches the fallback chain without SDK backoff delays. Upstream's own retry settings are untouched when the fork is off. Check where upstream passes `max_retries` (TRADINGAGENTS_LLM_MAX_RETRIES) and document it. Test both.
- [x] T2.7 X fetch live verification + T2.1 leftovers · slice F · owns: tradingagents/fork/sentiment/x_grok.py, tradingagents/fork/providers/grok_build.py, tests/fork/test_x_grok_followups.py, tests/integration/test_x_live.py, docs/probes/** (new files only) · deps: T2.1 · ETA 45m · attempts 0
  - Accept: `x_grok` no longer imports private `grok_build` helpers (`_NO_TOOL`, `_classify`, `_json_in_text`). They become public, documented functions in grok_build, and existing tests stay green.
  - Accept: usage (tokens, wall ms) is captured on every X fetch, including rejected or unavailable runs, and exposed on the result for T3.2 accounting.
  - Accept: the `-m integration` test `tests/integration/test_x_live.py` (a) makes one live X fetch for NVDA and asserts `status ok` with ≥1 completed `x_*` tool call, which verifies the T2.1 `tools_unverified()` fix live; (b) asserts the stream shows no non-`x_*` tool call. Run once (≤2 live calls including one retry on an xAI 5xx "capacity" error, MISTAKES #18) and record wall ms/tokens/outcome in `docs/probes/2026-10-25-xfetch-verified.md`, with no post text.
  - Accept: xAI capacity errors (HTTP 5xx in grok logs or stream) map to `unavailable: provider_capacity`, not timeout, when detectable from the stream or stderr. Unit test with a fixture.
- [x] T2.8 Scan/X consolidation + unknown asset class · slice A · owns: tradingagents/fork/scan.py, tradingagents/fork/lock.py, tradingagents/fork/sentiment/x_grok.py, tradingagents/fork/sentiment/apewisdom.py, tradingagents/fork/asset_class.py, tests/fork/test_scan_consolidation.py · deps: T2.5, T2.7 · ETA 45m · attempts 0
  - Accept: scan.py's private `completed_tools()` workaround is removed. The scan uses x_grok's fixed `parse_stream` (rawOutput.name authoritative, T2.7) through one shared public function, so there is a single implementation of "which tools ran". Existing scan + X tests stay green, including the live-shape fixture (`toolName: "X search:"`).
  - Accept: `lock.fork_home()` and `x_grok.fork_home()` become one shared helper (e.g. `tradingagents/fork/paths.py`, owned here). The scan no longer imports private `apewisdom._page`/`_Failure`; apewisdom exposes public equivalents and keeps aliases.
  - Accept: `asset_class.classify()` returns `unknown` for a symbol the lookup can't resolve and that isn't a known crypto base (e.g. X-only tickers like ZEC, HYPE). `scan --analyze-top` skips `unknown` symbols with a logged note. Tests cover it.
  - Accept: the X-buzz call records usage/wall_ms the same way the X fetch does (≈207 s, ≈153k tokens measured live, DECISIONS #44).
- [x] T2.9 Gate-2 fix: complete usage accounting (X fetch + structured retries) · slice A · owns: tradingagents/fork/usage.py, tradingagents/fork/sentiment/collect.py (additive), tradingagents/fork/fallback.py (additive), tests/fork/test_usage_complete.py · deps: T2.3 · ETA 45m · attempts 0 · (branch phase/2-sentiment)
  - Accept: fork_usage.json (and so role_calls) gets an `x_fetch` entry (provider grok_build, model, calls 1, tokens from the X fetch usage, wall_ms, status) on every run where the sentiment node tried an X fetch, including unavailable/rejected ones. Withheld or skipped fetches are not counted.
  - Accept: every underlying model call is counted, including upstream's structured-output timeout plus free-text retry (`agents/structured.py` fallback) and any LangChain-internal retry. A role's `calls` equals the number of provider invocations; tested with a fake model that fails structured once and succeeds on free text (2 calls).
  - Accept: totals include x_fetch. Existing usage tests stay green.
  - Accept (gate-2 add): `report_note` carries numbers/categories only, with no Grok themes or other model/post text, and the historical note says the "fork live feeds" were withheld.
- [x] T2.10 Gate-2 fix: Grok X-fetch hardening · slice B · owns: tradingagents/fork/sentiment/x_grok.py, tradingagents/fork/providers/grok_build.py, tradingagents/fork/sentiment/retail.py, tests/fork/test_x_hardening.py · deps: T2.8 · ETA 1h · attempts 0 · (branch phase/3-daily; phase 2 fixes land on the integration line, DECISIONS #46)
  - Accept: config isolation. Grok runs with `HOME` (and `GROK_HOME`) set to a per-run temp dir whose `.grok/` holds only a **symlink** to the real auth file. The file is never opened, read or copied by the fork, so MISTAKES #4 still holds. That keeps `~/.claude/settings.json`, Claude agents, user plugins/hooks, `config.toml` and MCP declarations out of the session. Prove it with `grok inspect` in that env plus ≤2 live X fetches (MISTAKES #18) that still authenticate and run X search. If auth breaks that way, fall back to a preflight that refuses the X fetch (`unavailable: mcp_declared`) whenever `grok mcp list` / inspect shows any MCP server or plugin hook, and record which path was taken.
  - Accept: `completed_tool_names` treats every `toolCallId` seen in the stream as foreign unless it completes with an `x_*` `rawOutput.name`. A started/failed/never-completed non-X call → `tools_unverified`. Tests cover started-only, failed and completed cases.
  - Accept: the version-pin cache is keyed on `(path, st_ino, st_mtime)`, so a replaced binary is re-checked. Record in the probe doc whether grok self-updates.
  - Accept: `retail._quote` reuses x_grok's quoting (ASCII-escaped JSON, `<`/`>` escaped), so a Reddit title can't forge `<end_of_*>` markers. Test it.
  - Accept: `run_cli` launches with `start_new_session=True`, and on timeout kills the whole process group (TERM, grace, KILL). A grandchild test covers it.

## Phase 3 — Daily copilot (unattended) · branch phase/3-daily · ETA 7h · status: done (v0.4.0)
Milestone: the weekday timer runs the scan + watchlist, records every decision, and writes a digest. Lean profile measured.
Gate: full + e2e green · tester runs `tradingagents daily` live once and reviews the digest · advisor sign-off → tag v0.4.0
- [x] T3.1 Decision-log store (SQLite, append-only) · slice A · owns: tradingagents/fork/store/**, tests/fork/test_store.py · deps: T1.6 · ETA 1h30 · attempts 0
  - Accept: numbered migrations create the ARCHITECTURE schema idempotently, in WAL mode. SQL triggers reject UPDATE/DELETE on `decisions` (tested).
  - Accept: a typed API writes runs, decisions, role_calls, x_payloads and scans, and reads the recent runs and ticker history.
- [x] T3.2 Record every analysis · slice A · owns: tradingagents/fork/recorder.py, tradingagents/graph/trading_graph.py (one post-propagate hook), tests/fork/test_recorder.py, tests/e2e/test_recording_e2e.py · deps: T3.1, T2.3 · ETA 1h · attempts 0
  - Accept: every analysis path (CLI, scan-promoted, daily, dashboard job) writes its run/decision/role_calls/x_payload rows. `inputs_hash` is sha256 of the canonical prefetched inputs.
  - Accept: `fork_usage.json` data lands in `role_calls`. A recorder failure never fails the analysis (it is logged instead).
- [x] T3.3 Doctor-before-daily health snapshot · slice B · owns: tradingagents/fork/health.py, tests/fork/test_health.py · deps: T1.5, T3.1 · ETA 45m · attempts 0
  - Accept: `health.snapshot()` stores, per subscription, ok/expires_at in the DB, and flags a Grok expiry ≤48h. An invalid Grok login yields `grok_ok=false` without raising.
- [x] T3.4 systemd user timer + installer · slice C · owns: scripts/systemd/tradingagents-daily.service, scripts/systemd/tradingagents-daily.timer, scripts/install-timer.sh, tests/fork/test_systemd_units.py · deps: — · ETA 45m · attempts 0
  - Accept: the timer has `OnCalendar=Mon..Fri *-*-* 08:00:00 America/New_York` and `Persistent=true`. The service runs `uv run --project <repo> tradingagents daily` with `TRADINGAGENTS_NO_UPDATE_CHECK=1`.
  - Accept: `systemd-analyze calendar` validates the schedule (the test skips if it is unavailable).
  - Accept: the installer is idempotent, supports `--uninstall` and prints the next trigger. Tests never enable the units.
- [x] T3.5 Watchlist + `tradingagents daily` + digest + lean profile · slice A · owns: tradingagents/fork/daily.py, tradingagents/fork/watchlist.py, tradingagents/fork/digest.py, tradingagents/fork/profiles.py, tradingagents/fork/cli.py, tradingagents/fork/scan.py (watchlist reader → watchlist.py; analyze-top env), examples/watchlist.example.toml, tests/fork/test_daily.py, tests/fork/test_digest.py, tests/fork/test_profiles.py · deps: T2.5, T3.2, T3.3 · ETA 2h · attempts 0 · (deps already added to pyproject by main: exchange-calendars)
  - Accept: `profiles.py`: `lean` (debate rounds 1, risk rounds 1, max tool rounds 8) is the default for daily, and `full` = upstream defaults, expressed as the env overrides the CLI child gets. Same-day prefetched data is reused: the X cache is per (symbol, date), and upstream's data cache dir is shared.
  - Accept: daily creates a parent `runs` row (kind=daily, trigger=timer|cli) and passes `TRADINGAGENTS_RUN_ID` + `TRADINGAGENTS_RUN_TRIGGER` to every analysis child, so the recorder attaches (T3.2). It also stores the scan and digest rows, takes `health.snapshot()` BEFORE taking the run lock (T3.3 note), and records per-ticker outcomes.
  - Accept: reads `<fork home>/watchlist.toml` (warns above 10 symbols). Weekends and NYSE holidays → "market closed", exit 0 (`exchange_calendars`; test 2026-11-26).
  - Accept: every analysis that `daily`, `scan --analyze-top` or a dashboard job starts passes `--analysts` explicitly, along with every other value the CLI would otherwise prompt for. A test runs with stdin closed and asserts no prompt or hang (DECISIONS #33).
  - Accept: order of work: health snapshot → scan → tickers in sequence, under the run lock. A second instance exits 3 with "already running".
  - Accept: one ticker's failure doesn't stop the rest. The run status is ok/degraded/failed.
  - Accept: the digest is written to `<fork home>/digests/YYYY-MM-DD.md` + `.html` (escaped). It holds rating, one-line thesis, change vs the previous decision, degraded flags, and calls/tokens/time per provider.
- [x] T3.6 Measured lean budget (live) · slice D · owns: tests/integration/test_daily_live.py, docs/probes/** · deps: T3.5 · ETA 45m · attempts 0
  - Accept: a live lean `tradingagents daily` on a 2-ticker temp watchlist (`-m integration`, tmp fork home + tmp DB) is recorded in docs/probes. It confirms ≤10 min median per ticker, that Opus is used only for the PM, and that the digest + DB rows exist. (Profile code moved into T3.5.)
- [x] T3.7 Enable the daily timer after a green manual daily run (owner authorised 2026-10-25, DECISIONS #45) · slice — · owns: — · deps: T3.4, T3.5 · ETA 15m · attempts 0
  - Accept: one manual `tradingagents daily` run on the owner's starter watchlist (`~/.tradingagents/fork/watchlist.toml`: SPY, QQQ, NVDA, AAPL, MSFT, TSLA, AMZN, BTC-USD, ETH-USD) completes with a digest. Main then runs `scripts/install-timer.sh`, and `systemctl --user list-timers` shows the next run (Mon 08:00 America/New_York). Evidence goes to docs/probes/.
- [x] T3.8 Gate-3 fix: daily robustness · slice A · owns: tradingagents/fork/daily.py, tradingagents/fork/scan.py, tests/fork/test_t38_daily_robustness.py · deps: T3.5 · ETA 1h · attempts 0
  - Accept: a SIGTERM handler, so a cancelled run row and its child group are cleaned up; per-day idempotency (an ok/degraded run for the date → exit 0 unless --force); a daily deadline (default 3h30m) that still writes the digest; stale running runs/jobs marked failed; a bounded lock wait for timer runs (20 min); `run_group` kills the group after a normal exit too (DECISIONS #50).
- [x] T3.9 Gate-3 fix: CLI safety, migration backup, release-worktree unit · slice B · owns: cli/main.py (seam), tradingagents/fork/store/db.py, scripts/systemd/tradingagents-daily.service, scripts/install-timer.sh, tests/fork/test_systemd_units.py, tests/fork/test_t39_cli_safety.py · deps: T3.4 · ETA 1h · attempts 0
  - Accept: Typer `pretty_exceptions_show_locals=False`; a SIGTERM handler in the analysis CLI entry; `conn.backup()` before any migration at version ≥1 (3 newest kept); ExecStart `uv run --no-sync`; the installer refuses when `.env` or `.venv` is missing (DECISIONS #50).
- [x] T3.10 Release worktree for the timer (main, ops) · slice — · owns: — · deps: T3.8, T3.9 · ETA 20m · attempts 0
  - Accept: a detached worktree at the Phase 3 release tag under `~/.tradingagents/release/` (outside the dev repo's working tree), `.env` symlinked, `uv sync --frozen` run, the timer reinstalled from it (WorkingDirectory/ExecStart point at the release worktree), and the `systemd-run` doctor proof repeated from it. RUNBOOK documents how to roll the release forward.

## Phase 4 — Local dashboard (read + trigger) · branch phase/4-dashboard · ETA 7h · status: done (v0.5.0)
Milestone: a localhost **dark trading-terminal** dashboard (owner choice, DECISIONS #45) showing every piece of data the fork collects: runs, decisions, reports, scans, X/retail sentiment, price charts with decision markers, per-provider usage and quota, health. It triggers jobs through a single-worker queue.
Gate: full + e2e (CLI + web) green · tester click-through with screenshots in docs/screenshots/phase-4/ · advisor sign-off (security) → tag v0.5.0
Design rules for every T4.x: a dense dark terminal look, using the builder's frontend-design skill:
- **Colour and type:** monospace numerals, rating badges coloured by meaning (Buy/Overweight green, Hold amber, Sell/Underweight red), and `prefers-reduced-motion` respected.
- **Assets:** every asset (htmx, chart lib, fonts) vendored with its licence; no CDN and no external requests.
- **Responsiveness:** responsive down to 1280px and readable at 1920px.
- **Page states:** every page has empty, loading and error states.
- **Components:** shared components (cards, badges, tables, sparklines) live in `templates/_components.html` and `static/app.css`.
- [x] T4.1 Dashboard skeleton + design system + pytest-playwright wiring · slice A · owns: tradingagents/fork/dashboard/__init__.py, tradingagents/fork/dashboard/app.py, tradingagents/fork/dashboard/templates/base.html, tradingagents/fork/dashboard/templates/_components.html, tradingagents/fork/dashboard/templates/home.html, tradingagents/fork/dashboard/static/**, tradingagents/fork/dashboard/cli.py, tradingagents/fork/dashboard/__main__.py, tests/e2e/web/conftest.py, tests/e2e/web/test_home.py, .claude/factory.json · deps: T3.1, T3.3 · ETA 1h30 · attempts 0 · (stacked on phase/3-daily; deps fastapi/jinja2/uvicorn/python-multipart/pytest-playwright already in pyproject; main wires `dashboard.cli.register(app)` into fork/cli.py after T3.5 merges)
  - Accept: the home page is a terminal-style overview:
    - a health strip: 3 subscriptions, Grok expiry, last daily run, run lock state;
    - today's watchlist cards: symbol, latest rating badge, 1-line thesis, sparkline, degraded flag;
    - the latest scan's top 5;
    - recent runs.
    - Shared components and a dark design system are in place (see Design rules).
  - Accept: `tradingagents dashboard` serves on 127.0.0.1:8765 and refuses non-loopback hosts. `/` renders the health banner + recent runs from a seeded DB.
  - Accept: pytest-playwright runs with `--browser-channel chrome` (system Chrome, headless). The server runs on a free port with a seeded tmp DB. A screenshot is saved to `docs/screenshots/phase-4/home.png`.
  - Accept: htmx is vendored with its version + licence header. A test asserts the page makes no non-localhost requests.
  - Accept: factory.json changes: `app.start`/`app.url` point at the dashboard, and the `e2e` command runs the CLI and web e2e together.
- [x] T4.2 Runs, run detail, ticker history pages · slice B · owns: tradingagents/fork/dashboard/routes/runs.py, tradingagents/fork/dashboard/templates/runs.html, tradingagents/fork/dashboard/templates/run.html, tradingagents/fork/dashboard/templates/ticker.html, tests/fork/test_dash_runs.py, tests/e2e/web/test_runs.py · deps: T4.1 · ETA 1h30 · attempts 0
  - Accept: the runs list shows status/duration/degraded badges. Run detail shows decisions plus role calls (provider/model/tokens/time). The ticker page shows the decision history.
  - Accept: all DB text is autoescaped (XSS test with a `<script>` thesis).
- [x] T4.3 Report viewer · slice C · owns: tradingagents/fork/dashboard/routes/reports.py, tradingagents/fork/dashboard/templates/report.html, tests/fork/test_dash_reports.py, tests/e2e/web/test_reports.py · deps: T4.1 · ETA 1h · attempts 0
  - Accept: serves files only from inside the results dir. `../`, absolute paths, encoded traversal and symlink escapes → 404 (unit tests).
  - Accept: report HTML is served with CSP `script-src 'none'`.
- [x] T4.4 Scans + health pages · slice D · owns: tradingagents/fork/dashboard/routes/scans.py, tradingagents/fork/dashboard/routes/health.py, tradingagents/fork/dashboard/templates/scans.html, tradingagents/fork/dashboard/templates/health.html, tests/fork/test_dash_scans.py, tests/e2e/web/test_scans_health.py · deps: T4.1 · ETA 1h · attempts 0
  - Accept: the scans list + detail show sources and the degraded flag. `/api/health` returns JSON. The banner warns when Grok expires within 48h (seeded) and when the last daily run is older than one trading day.
- [x] T4.5 Job queue + trigger runs from the browser · slice E · owns: tradingagents/fork/jobs.py, tradingagents/fork/dashboard/routes/jobs.py, tradingagents/fork/dashboard/templates/jobs.html, tests/fork/test_jobs.py, tests/e2e/web/test_jobs.py · deps: T4.1, T3.5 · ETA 2h · attempts 0
  - Accept: `POST /jobs` validates its input: ticker `^[A-Z0-9.^=-]{1,15}$`, ISO date ≤ today, kind ∈ analysis|scan|daily. A foreign Origin/Host → 403.
  - Accept: a single worker runs each job as a CLI subprocess under the shared run lock. Jobs stay queued while the timer holds the lock. Progress shows via HTMX polling of the log tail.
  - Accept: cancelling a queued job → cancelled. Cancelling a running job → SIGTERM + cancelled. On restart, orphaned `running` jobs are marked failed.
  - Accept: a web E2E triggers an offline analysis (fake CLIs + fixtures) and sees it complete.
- [x] T4.6 Ticker deep-dive: price chart with decision markers + sentiment panels · slice F · owns: tradingagents/fork/dashboard/routes/ticker_detail.py, tradingagents/fork/dashboard/templates/ticker_detail.html, tradingagents/fork/dashboard/static/vendor/lightweight-charts*, tradingagents/fork/dashboard/static/ticker.js, tradingagents/fork/dashboard/prices.py, tests/fork/test_dash_ticker_detail.py, tests/e2e/web/test_ticker_detail.py · deps: T4.2 · ETA 1h30 · attempts 0
  - Accept: `/tickers/{symbol}/detail` shows these panels:
    - a candlestick chart from cached OHLCV (upstream data cache or yfinance through a server-side fetch, cached on disk, never from the browser), with markers at each decision date coloured by rating;
    - the X sentiment panel: score gauge, volume trend, themes, notable posts as escaped text + links with `rel="noopener noreferrer"`;
    - the retail panel: StockTwits, Reddit and ApeWisdom rank/Δ;
    - per-role decision breakdown: research manager, trader, PM rationale excerpts;
    - forward-score chips once T5.1 exists. Hidden gracefully until then.
  - Accept: the chart library is vendored (TradingView lightweight-charts, Apache-2.0, licence file kept). The page works with JS off for everything except the chart, which falls back to a table. Price-fetch failure → panel error state, not a 500.
- [x] T4.7 Usage, quota & providers page · slice G · owns: tradingagents/fork/dashboard/routes/usage.py, tradingagents/fork/dashboard/templates/usage.html, tests/fork/test_dash_usage.py, tests/e2e/web/test_usage.py · deps: T4.1, T3.2 · ETA 1h · attempts 0
  - Accept: `/usage` shows per day and per provider (chatgpt, claude_code, grok_build, grok X fetch/buzz): calls, tokens in/out, wall time, fallbacks, failures by category. It has a 14-day sparkline per provider and the role → provider/model map in effect (from the fork config). Data comes from role_calls + x_payloads + scans in the decision DB. Empty state when no data.
- [x] T4.8 Home + cross-page polish · slice H · owns: tradingagents/fork/dashboard/app.py, tradingagents/fork/dashboard/templates/home.html, tradingagents/fork/dashboard/static/app.css, tests/e2e/web/conftest.py, tests/fork/test_dash_app.py, tests/e2e/web/test_home.py · deps: T4.4, T4.6 · ETA 1h · attempts 0
  - Accept: the home banner uses `routes.health.health_banner`, so `_health_view` and the T4.4 panel logic aren't duplicated. Watchlist cards show real sparklines from T4.6's price helper (last 30 sessions, server-side SVG), and cards link to `/tickers/{s}/detail`. Home shows today's digest link when one exists.
  - Accept: e2e screenshots are written only when `UPDATE_SCREENSHOTS=1`; otherwise they go to tmp. A normal e2e run must leave the git tree clean (currently every run rewrites docs/screenshots/phase-4/*.png).
  - Accept: a nav entry or link exists for every page (Reports, Jobs, Accuracy placeholder until T5.2). A visual pass at 1280 and 1920 shows no overflow or contrast issue, using the frontend-design skill.

## Phase 5 — Forward scoring, A/B & upstream sync · branch phase/5-scoring · ETA 5h · status: done (v0.6.0)
Milestone: decisions are scored honestly forward, providers are compared on the final call, and upstream releases can be pulled in safely.
Gate: full + e2e green · tester screenshots of the accuracy page · advisor sign-off → tag v0.6.0
- [x] T5.1 Settlement engine + `tradingagents settle` · slice A · owns: tradingagents/fork/scoring.py, tradingagents/fork/cli.py, tradingagents/fork/daily.py, tests/fork/test_scoring.py · deps: T3.5 · ETA 1h30 · attempts 0
  - Accept: settles decisions older than h ∈ {1,5,20} trading days (exchange calendar; calendar days for crypto). Each settlement records ret, bench_ret (SPY / regional index / BTC-USD), excess and hit:
    - Buy/Overweight → hit if excess > 0;
    - Sell/Underweight → hit if excess < 0;
    - Hold → hit if |excess| < 1%.
  - Accept: settlement is idempotent and uses only prices dated ≤ the settle date (fixture tests). Daily runs `settle` first.
- [x] T5.2 Accuracy page · slice B · owns: tradingagents/fork/dashboard/routes/accuracy.py, tradingagents/fork/dashboard/templates/accuracy.html, tests/fork/test_dash_accuracy.py, tests/e2e/web/test_accuracy.py · deps: T5.1, T4.1 · ETA 1h · attempts 0
  - Accept: shows hit-rate + mean excess by PM provider, asset class and horizon, with n. Groups with n<20 are labelled "not significant". Any historical backtest is labelled "contaminated: model knows the future".
- [x] T5.3 Shadow A/B for the final call · slice C · owns: tradingagents/fork/shadow.py, tradingagents/fork/store/migrations/0002_shadow.sql, tests/fork/test_shadow.py · deps: T3.2 · ETA 1h30 · attempts 0
  - Accept: config `shadow.portfolio_manager = "chatgpt:deep"` (off by default) re-runs only the PM step on the alternate provider with identical inputs. It records a decision with `shadow=1` that is never shown as the main call; the accuracy page compares them.
- [x] T5.4 Upstream sync script · slice D · owns: scripts/sync-upstream.sh, tests/fork/test_sync_upstream.py · deps: — · ETA 45m · attempts 0
  - Accept: the script:
    - fetches upstream with `--no-tags`;
    - creates `sync/upstream-<date>` from develop;
    - merges upstream/main, runs full + e2e, and prints a conflict summary;
    - never pushes and never touches main.
  - Accept: tested against a temp git repo.
- [x] T4.9 Real-data fixes: report-view CSP, dead report links, integration-test isolation, deadline clock · slice A · owns: dashboard routes/reports.py + report.html, routes/ticker_detail.py + ticker_detail.html, tradingagents/fork/daily.py, tests/integration/conftest.py, tests/fork/test_t49_fixes.py · deps: T4.8 · ETA 1h · attempts 0 · (branch phase/5-scoring)
  - Accept: zero CSP console violations on report pages (original HTML only in a sandboxed iframe); report links only render when resolvable, and an unresolvable decision gets a styled 200 page; integration tests are isolated from the real fork DB/home; the deadline clock starts at the top of `run()`.
- [x] T5.5 Self-benchmark scoring → CASH · slice B · owns: tradingagents/fork/scoring.py, tests/fork/test_scoring_selfbench.py · deps: T5.1 · ETA 30m · attempts 0
  - Accept: when the benchmark equals the symbol (e.g. BTC-USD, SPY), score against cash (bench_ticker CASH, bench_ret 0, excess = ret); tests for BTC Underweight falling = hit and SPY Overweight rising = hit.
- [x] T5.6 Gate-5 fix: honest settlement timing · slice A · owns: tradingagents/fork/scoring.py, tradingagents/fork/shadow.py (decided_at passthrough), tests/fork/test_scoring_honest.py · deps: T5.5 · ETA 1h · attempts 0
  - Accept: entry = the first close strictly after decided_at (XNYS 16:00 NY, crypto 00:00 UTC, non-US first weekday close); horizons count from the entry; exact close dates for US/crypto; ≤5d staleness only for entry/non-US; future as_of rejected (exit 2); Hold band base×√h (1% eq/ETF, 3% crypto) (DECISIONS #52).
- [x] T5.7 Gate-5 fix: accuracy attribution + paired A/B + shadow isolation + recorder order · slice B · owns: dashboard routes/accuracy.py + accuracy.html, tradingagents/fork/store/api.py, tradingagents/fork/recorder.py, tests/fork/test_t57_fixes.py · deps: T5.3 · ETA 1h · attempts 0
  - Accept: PM groups credit the provider that answered (role_calls); A/B from pairs only (same run, ticker, trade_date, both settled); shadow excluded from ticker_history/run_detail/n_decisions by default; record_shadow runs after the payloads and finish_run (DECISIONS #52).
- [x] T4.10 Gate-4 fix: jobs gated off by default (TRADINGAGENTS_DASHBOARD_JOBS=1), orphan group kill, 3×grace for scan/daily, post-run cooldown for the timer, cross-site non-navigate 403, Referrer-Policy same-origin, stricter TICKER_RE · slice A · owns: fork/jobs.py, routes/jobs.py, app.py, jobs.html, tests · deps: T4.5 · attempts 0
- [x] T4.11 Gate-4 fix: aligned markdown tables → classes (no inline style), ticker detail renders cache-only, symbol validation · slice B · owns: routes/reports.py, routes/ticker_detail.py, reports.css, watchlist.py, tests · deps: T4.3, T4.6 · attempts 0
- [x] T4.12 Chart error/stale states (specific messages, stale notice, template guard) · slice C · owns: static/js/ticker.js, ticker_detail.html/.py/.css, tests · deps: T4.11 · attempts 0
- [x] T4.13 Orphan recovery only under the run lock (skip when held) · slice D · owns: fork/jobs.py, tests · deps: T4.10 · attempts 0
- [x] T5.8 Gate-5 round-2 fix: crypto entry = bar of decided_at's UTC date; non-US entry close searched forward; docstring; drop horizon_date · slice A · owns: fork/scoring.py, tests · deps: T5.6 · attempts 0

## Phase 6 — Follow-ups (post v0.6.0; DECISIONS #56–#58) · status: done (v0.7.0)
- [x] T5.9 Non-US benchmark entry close searched forward (`_close_on_or_after(ref, c0[0])` for b0: from the own entry bar, so both legs cover the same window), plus missing-index-bar and slipped-own-bar tests (v0.6.1) · slice A · owns: tradingagents/fork/scoring.py, tests/fork/test_t59_bench_entry.py · deps: T5.8 · ETA 20m · attempts 0
  - Accept: a non-US decision whose benchmark index has no bar on the entry date uses the first index close on or after the entry date (≤5 days), never one before decided_at.
- [x] T4.14 (v0.6.2) Claim jobs with pid=None and set the pid only after spawn, so a second dashboard's orphan recovery can't hit the first dashboard's own process group in the lock hand-off window · slice B · owns: tradingagents/fork/jobs.py, tests/fork/test_t414_claim_pid.py · deps: T4.13 · ETA 20m · attempts 0
  - Accept: between claim and spawn the job row has pid NULL; recovery treats NULL-pid `running` rows older than N minutes as orphaned without killing anything.
- [x] T4.15 (v0.6.4; also refreshes stale cards, attempts 1) Overview cards fill their own prices: a card whose price cache is cold lazy-loads its sparkline + last close from a watchlist-only fragment (HTMX `load`), so a fresh desk never shows "no prices" for tickers nobody opened · slice C · owns: tradingagents/fork/dashboard/app.py, tradingagents/fork/dashboard/routes/home_prices.py, tradingagents/fork/dashboard/templates/home.html, tests/fork/test_t415_home_prices.py, tests/e2e/web/test_t415_home_prices.py · deps: T4.8 · ETA 40m · attempts 0
  - Accept: warm cache renders inline as before (no lazy element); cold cache renders a lazy element per card that, in real Chrome, becomes a sparkline + close; the fragment serves watchlist symbols only (else 404), never raises, and shows "no prices" with a reason on failure; tests stay offline.
- [x] T3.11 (v0.6.3; stamped in `begin_checkpoint`, which both `propagate` and the interactive CLI call) A standalone analysis run (CLI, not a daily child) records its real start: `propagate` captures the start time and the recorder passes it to `start_run`, so the Runs page stops showing 0s · slice D · owns: tradingagents/fork/recorder.py, tradingagents/graph/trading_graph.py (one seam line), tests/fork/test_t311_run_started.py · deps: T3.4 · ETA 20m · attempts 0
  - Accept: a standalone run's `started_at` is the propagate start and `finished_at` the record time; runs attached via `TRADINGAGENTS_RUN_ID` and `decided_at` are unchanged.
- [x] T4.16 (v0.6.6) Gate must-fix 1 (DECISIONS #57): orphan recovery also spares young scan/daily rows with a pid (the child takes the run lock only after Python imports, so a second dashboard could kill it in the spawn→lock gap); helper renamed `_is_young`; `test_pid_is_null_until_spawn` fake returns a valid status ("done") · slice E · owns: tradingagents/fork/jobs.py, tests/fork/test_t414_claim_pid.py · deps: T4.14 · ETA 15m · attempts 0
  - Accept: a running scan row whose pid is a live fake leader is not killed at age 5 s, and is killed + failed once backdated past 600 s; NULL-pid behaviour unchanged.
- [x] T4.17 (v0.6.5) Gate must-fix 2 (DECISIONS #57): the home-price fragment backs off 15 min per symbol after a failed fetch (serves `allow_fetch=False` meanwhile), so a bad symbol or a Yahoo rate limit can't trigger a refetch on every Overview view; the `#no-price-cache` copy no longer says prices wait for a chart view · slice F · owns: tradingagents/fork/dashboard/routes/home_prices.py, tradingagents/fork/dashboard/templates/home.html, tests/fork/test_t415_home_prices.py · deps: T4.15 · ETA 15m · attempts 0
  - Accept: with the fetch patched to fail, two fragment GETs make exactly one fetch call; after the backoff expires (patched clock) it fetches again.
- [ ] Later (nice-to-haves, DECISIONS #57): idle-tick `recover_orphans` every 5 min; `prices.ohlcv` never narrows a cache entry (widen `first` to the entry's start); cap non-US benchmark window offsets at 2 days (`bench_window_mismatch`); `_is_our_group_leader` checks /proc starttime after the job's started_at.
- [?] T6.1 Owner: approve rolling the production timer from the v0.4.0 release clone to v0.7.0 (adds settle, dashboard and follow-up fixes). Preconditions: settlements = 0, a `sqlite3 .backup` right before, steps in RUNBOOK. Not urgent: nothing is due before 2026-10-27 00:00Z.
- [?] T6.2 Owner: decide whether to keep or remove the stray run #2 / decision 11 (a builder's manual live smoke, 2026-10-25). Deleting data needs owner sign-off.
- [?] T6.3 Owner: `/approve` develop → main.
