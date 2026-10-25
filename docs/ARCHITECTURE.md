# ARCHITECTURE — TradingAgents (ardiniko fork)

Base: TauricResearch/TradingAgents v0.7.0 (Python ≥3.11, LangChain + LangGraph, Typer/Rich CLI, 28k LOC, 1361 unit tests). The fork is **additive**. New code lives in `tradingagents/fork/` (plus `tests/fork/` and `tests/e2e/`). Upstream files get only small, named seams (listed below), so `git merge upstream/main` stays cheap.

## Stack (choice · why · rejected alternative)
| Layer | Choice | Why | Rejected |
|---|---|---|---|
| Runtime | Python 3.13 via `uv` (`.python-version`, `uv.lock`) | upstream stack; uv works in fresh worktrees | pip/requirements.txt (no lock), Docker (subscription logins live on the host) |
| Agent graph | upstream LangGraph graph, unchanged | keep upstream behaviour and merges | rewriting the graph |
| GPT | upstream `chatgpt` provider (Codex OAuth PKCE → Responses API, native tool calls) | already built and tested upstream; Pro has no 5-hour cap | `codex exec` subprocess (no native tools) |
| Claude | `claude_code` provider = upstream **PR #1564** cherry-picked unchanged, plus isolation flags via config `extra_args` | the only Anthropic-permitted subscription route (the unmodified `claude -p`) | Agent SDK on subscription login (not permitted), direct OAuth or CLIProxyAPI (prohibited/blocked) |
| Grok | `grok_build` provider (new, `tradingagents/fork/providers/grok_build.py`) on `grok -p --output-format json [--json-schema]` | SuperGrok subscription; the only subscription with X search (`x_keyword_search`, `x_semantic_search`, `x_thread_fetch`) | xAI API (paid per token + $5/1k posts) |
| CLI-provider capability | text + JSON-schema only, **no tool-call emulation** used; config validation refuses tool roles on CLI providers | emulation is the least reliable part; no CLI-backed role needs tools | emulated `bind_tools` (PR #1564 ships it; it stays dormant) |
| Scheduling | systemd **user** timer `OnCalendar=Mon..Fri 08:00 America/New_York`, `Persistent=true`; NYSE holidays via `exchange_calendars` | handles US/UK DST drift; catches up after sleep | cron (no TZ per job, no catch-up) |
| Fork storage | SQLite `~/.tradingagents/fork/decisions.db` (stdlib `sqlite3`, WAL) | one file, append-only decision log + jobs + settlements | Postgres (needless service) |
| Dashboard | FastAPI + Jinja2 + HTMX (vendored `htmx.min.js`, no CDN) + uvicorn on 127.0.0.1:8765 | Python only, server-rendered, tiny | React/Next (Node toolchain), Streamlit (hard to E2E, heavy) |
| E2E | `pytest` offline CLI E2E (`-m e2e`) from Phase 0; `pytest-playwright` with `channel="chrome"` for the dashboard from Phase 4 | one Python toolchain (owner decision) | `@playwright/test` (adds Node to a Python repo) |
| Lint | ruff (upstream config); imports sorted per edit; **no `ruff format`** of upstream files | upstream defers formatting to avoid mass conflicts | whole-repo format |

## Reused instead of built
| Need | Tool/library/service | Licence/cost |
|---|---|---|
| Multi-agent analysis, reports, memory log, checkpoints | upstream TradingAgents | Apache-2.0 |
| ChatGPT-plan provider | upstream `chatgpt` provider | Apache-2.0 |
| Claude Code CLI provider | upstream PR #1564 (open, mergeable, tested) | Apache-2.0 (upstream contribution) |
| StockTwits + Reddit RSS clients | upstream `dataflows/vendors/stocktwits.py`, `reddit.py` (currently unrouted) | Apache-2.0 |
| Look-ahead guard | upstream `dataflows/date_window.py` (`as_of`, `in_window`, `is_historical`) | Apache-2.0 |
| Reddit/4chan mention ranks | ApeWisdom public API | free, keyless |
| NYSE trading calendar | `exchange_calendars` | Apache-2.0 |
| Web | FastAPI, Jinja2, uvicorn, htmx | MIT/BSD/0BSD |
| Browser E2E | pytest-playwright + system Chrome | Apache-2.0 |

## Components
```
                 systemd user timer (08:00 America/New_York, Mon–Fri)
                                   │
   CLI: tradingagents [analyse | scan | daily | doctor | dashboard]  ◄── dashboard job queue (1 worker)
                                   │            (global run lock: ~/.tradingagents/fork/run.lock)
                                   ▼
        tradingagents/fork/roles.py ── llm_for(role) ──► provider registry (llm_clients/factory.py)
          role map + capability check + fallback chain       ├─ chatgpt     → chatgpt.com Codex backend (HTTPS, OAuth)
                                   │                          ├─ claude_code → subprocess `claude -p` (isolated)
                                   ▼                          └─ grok_build  → subprocess `grok -p`
   upstream LangGraph: analysts ║ (market·sentiment·news·fundamentals, chosen per asset class)
        → bull/bear → research manager → trader → risk debate → portfolio manager
                                   │
   sentiment prefetch (fork/sentiment/): Grok X payload (live only) + StockTwits + Reddit RSS + ApeWisdom
                                   │
                                   ▼
   outputs: upstream report tree + complete_report.html (~/.tradingagents/results)
            fork decision log + usage + X payloads (~/.tradingagents/fork/decisions.db)
            scans/ digests/ (~/.tradingagents/fork/)
                                   │
                                   ▼
   dashboard (FastAPI, 127.0.0.1:8765): runs · decisions · reports · scans · accuracy · health · trigger jobs
```

### Default role map (lean, owner decision 2026-10-25)
| Role | Provider · model (resolved at T1.2 from live model lists) | Needs tools | Fallback |
|---|---|---|---|
| market / news / fundamentals analysts | chatgpt · quick (gpt-6-luna family) | yes | none (run fails, recorded) |
| sentiment analyst | grok_build · grok-4.7 (no tools; X data prefetched) | no | chatgpt quick |
| bull / bear researchers | chatgpt · quick | no | claude_code sonnet |
| research manager, trader | chatgpt · deep (gpt-6-sol family) | no (structured) | claude_code opus |
| risk debaters (3) | chatgpt · quick | no | claude_code sonnet |
| portfolio manager (final call) | claude_code · opus | no (structured) | chatgpt deep |
| memory reflection | chatgpt · quick | no | — |
| X sentiment fetch (data, not a role) | grok_build · grok-4.7 + X-tool allowlist | grok-internal | free sources only (degraded) |

### Upstream seams (the only upstream files the fork edits)
| File | Seam | Task |
|---|---|---|
| `llm_clients/factory.py` | PR #1564's `claude_code` branch (as upstream wrote it) + one call into `fork.providers.register()` | T1.1, T1.2 |
| `llm_clients/claude_code_client.py` (PR #1564 file) | ≤6-line seam: `extra_args` + `env` fields on `ChatClaudeCode`, defaults keep the PR's behaviour | T1.3 |
| `graph/setup.py` / `graph/trading_graph.py` | `llm_for(role)` resolver instead of tier lookup, behind `config["fork"]["roles"]` (absent → upstream behaviour) | T1.2 |
| `agents/analysts/sentiment_analyst.py` | hook (+7 lines): `for_node()` from `fork.sentiment.collect` appends the social prompt block + report note and returns `degraded` | T2.3 |
| `agents/state.py` | one optional `degraded: list[str]` field on `AgentState` (read with `.get("degraded", [])`; absent when fork off) | T2.3 |
| `graph/setup.py` `_analyst_graph` | social analyst subgraph's `output_schema` also passes `degraded` (other analysts unchanged) | T2.3 |
| `graph/trading_graph.py` | fork usage reset/write in `create_run_state`/`record_decision`; `asset_class.with_crypto_benchmark` in `__init__`; `asset_class.prepare_graph` in `begin_checkpoint`; role-map digest in `_run_signature` | T1.6, T1.9, T2.4 |
| `cli/main.py` | one line registering the fork commands (`doctor`, `scan`, …) | T1.5 |
| `tests/conftest.py` | one line enabling the fork's PATH sandbox fixture | T0.1 |
| `pyproject.toml`, `.env.example`, `.gitignore` | dev dependency group, fork deps, commented API keys, factory ignores | kickoff, T0.2, T2.x, T4.1 |

## Data schema (SQLite `decisions.db`, created by T3.1; migrations are numbered SQL files under `tradingagents/fork/store/migrations/`)
Authoritative definition: `tradingagents/fork/store/migrations/0001_init.sql`. API: `from tradingagents.fork import store`; every function takes `conn` first.
- Connection settings: WAL, `foreign_keys=ON`, busy_timeout 10 s, autocommit. Multi-statement writes use `store.transaction()` (BEGIN IMMEDIATE). CHECK constraints guard enums and `json_valid()` guards JSON columns.
- `runs(id, kind[analysis|scan|daily|settle], started_at, finished_at, status[running|ok|degraded|failed|cancelled], trigger[cli|timer|dashboard|scan], fork_version, upstream_version, error_category, notes JSON)`
- `decisions(id, run_id, ticker, asset_class, trade_date, decided_at, rating, thesis, report_path, inputs_hash, degraded_flags JSON, shadow, role_map JSON)`: **append-only** (triggers block UPDATE/DELETE).
- `role_calls(id, run_id, decision_id, ticker, role, provider, model, effort, calls, failures, input_tokens, output_tokens, wall_ms, fallback_from)`: one row per (role, provider), so fallbacks stay visible.
- `x_payloads(id, run_id, ticker, trade_date, fetched_at, status, reason, cashtag, payload JSON, usage JSON)` · `retail_payloads(id, run_id, ticker, trade_date, fetched_at, payload JSON)`
- `scans(id, run_id, created_at, top_n, degraded, degraded_reasons JSON, sources JSON, items JSON, usage JSON, md_path, json_path)`
- `health_snapshots(id, taken_at, ok, payload JSON)` · `digests(id, run_id, day, md_path, html_path, created_at)`
- `settlements(id, decision_id, horizon_days, settled_at, close_at_decision, close_at_horizon, ret, bench_ticker, bench_ret, excess, hit, UNIQUE(decision_id, horizon_days))`: **append-only**.
- `jobs(id, kind, params JSON, status[queued|running|done|failed|cancelled], created_at, started_at, finished_at, run_id, pid, log_path, error_category)`: `claim_next_job` is atomic, and a terminal status can't be left.
- `error_category` and the x_payload `reason` must match `^[a-z0-9_]{1,40}$` (MISTAKES #19). Text is stored as-is; escaping is the renderer's job.

## APIs (dashboard, all 127.0.0.1, no auth, HTML via HTMX unless noted)
| Endpoint | Method | Request → Response |
|---|---|---|
| `/` | GET | health banner + today's digest + recent runs |
| `/runs`, `/runs/{id}` | GET | run list / run detail (decisions, role calls, degraded flags) |
| `/tickers/{symbol}` | GET | decision history + settlements |
| `/reports/{run_id}/{path}` | GET | file from the results dir (resolved path must stay inside it) |
| `/scans`, `/scans/{id}` | GET | trend scans |
| `/accuracy` | GET | forward scores by provider/role/asset class |
| `/jobs` | GET / POST | list / enqueue `{kind, ticker?, date?, top?}` (validated) |
| `/jobs/{id}/cancel` | POST | cancel a queued job (a running one: SIGTERM to its subprocess) |
| `/api/health` | GET (JSON) | `{subscriptions:{chatgpt,claude,grok:{ok,expires_at}}, last_daily, lock_held}` |

## Security model
- No secrets in the fork's code paths. Each CLI owns its credentials; the fork passes no tokens and never logs CLI stderr lines that look like tokens (redaction filter).
- `claude -p` runs with `--tools "" --setting-sources "" --strict-mcp-config --disable-slash-commands --exclude-dynamic-system-prompt-sections --no-session-persistence --system-prompt <role>`, in a temp working dir, so user hooks, CLAUDE.md, skills and MCP don't load. Measured: 1.1k context tokens and 2.3s, vs 28k/4.5s without the flags.
- `grok -p` runs from a temp dir with `--tools ""` (plain roles) or an explicit X-tool allowlist (the X fetch). It never runs with `--always-approve`, file tools or terminal tools.
- Untrusted text (posts, news, web) is wrapped as quoted data in prompts and HTML-escaped (Jinja autoescape) in the dashboard.
- The dashboard binds 127.0.0.1 only. POST endpoints check `Origin`/`Host` to block cross-site requests from other local pages.

## Configuration & environments (.env keys — names only)
- Used: `SEC_EDGAR_USER_AGENT`, `FRED_API_KEY`.
- Optional upstream overrides: `TRADINGAGENTS_*` (see `.env.example`).
- Fork: `TRADINGAGENTS_ROLE_<ROLE>` (e.g. `TRADINGAGENTS_ROLE_PORTFOLIO_MANAGER=claude_code:opus`), `TRADINGAGENTS_FORK_HOME` (default `~/.tradingagents/fork`), `TRADINGAGENTS_DASHBOARD_PORT` (default 8765).
- Fork config keys (`config["fork"]`): `roles` (role map overrides), `analysts_by_asset_class` (per-class analyst sets; "sentiment" is an alias for "social"), and `cashtags` (symbol → cashtag overrides, e.g. `{"VOD.L": "$VOD"}`; unmapped non-US symbols skip X/StockTwits).
- Upstream provider API keys are commented out in `.env.example`; this fork uses subscriptions only.

## Local services (compose.yaml)
None needed. `compose.yaml` holds a placeholder `busybox` service only, so `factory preflight` doesn't start upstream's interactive `docker-compose.yml`. Upstream Docker use is unchanged (`docker compose -f docker-compose.yml ...`).
