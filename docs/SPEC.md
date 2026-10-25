# SPEC — TradingAgents (ardiniko fork)
_Owner-approved scope. Factory decides how; this file decides what. Last updated: 2026-10-25_

## End goal & success metric
- Goal: a personal **research copilot** on top of TauricResearch/TradingAgents v0.7.0 that runs only on the owner's own subscriptions (Claude Max 20x, ChatGPT Pro, SuperGrok via Grok Build), adds X/retail trend intelligence, runs a daily watchlist unattended, and shows everything in a local dashboard. The owner places trades manually; the app never trades.
- Success metrics:
  1. **Zero API spend:** 0 paid API keys configured; every LLM call goes through `chatgpt`, `claude_code` or `grok_build` (verifiable from the decision log), from Phase 1.
  2. **Daily reliability:** the weekday watchlist (≤10 tickers) completes ≥95% of NYSE trading days over any 20-day window, from Phase 3 + 20 trading days. Degraded runs (Grok down) count as complete but are flagged.
  3. **Speed:** median wall-clock per ticker ≤ 10 min on the default role map. Whole watchlist ≤ 90 min.
  4. **Quota:** a full daily watchlist uses ≤ 15% of a Claude Max 5-hour window (only the final PM call is on Opus) and never trips a ChatGPT Pro limit (measured and logged per run).
  5. **Decision quality (tracked, not gated):** forward hit-rate and excess return vs benchmark at 1/5/20 trading days, per provider and role, shown on the dashboard from Phase 5.

## Users
| Persona | Need | Frequency |
|---|---|---|
| Owner (single user, technical) | Pre-market calls on a watchlist, on-demand deep dives, trend ideas from X/Reddit, honest scoring of past calls | Daily (weekday morning) + ad hoc |

No other users. Subscription OAuth must never be shared or exposed to other people.

## Core flows (each has acceptance criteria → tests)
1. **On-demand analysis** (exists upstream; keep working): `tradingagents --ticker NVDA --date 2026-10-23 --save --no-show`, or the interactive CLI.
   - Accept: with the default fork role map, a run completes end to end and writes the report tree plus `complete_report.html`.
   - Accept: every LLM call is attributed to `chatgpt`, `claude_code` or `grok_build` in the run's usage log.
   - Accept: the offline E2E (fake CLIs + recorded data) passes on every Stop gate.
2. **Subscription providers & role map:**
   - Accept: `claude_code` runs the unmodified `claude -p` binary with tools off and the isolation flags. A unit test asserts the exact argv. Context per call is ≤ 2k tokens before the prompt.
   - Accept: `grok_build` runs `grok -p` with no tools for plain roles. It runs with only the X-search tool allowlist for X sentiment.
   - Accept: the role map assigns every agent role a provider + model (+ effort), with env overrides `TRADINGAGENTS_ROLE_<ROLE>=provider:model`.
   - Accept: loading a config that maps a tool-using role (market/news/fundamentals analysts) to a CLI provider fails with a clear error.
   - Accept: on a rate-limit or auth error, a role falls back along its configured chain (only to capable providers). The fallback is logged.
   - Accept: `tradingagents doctor` reports, for each subscription, logged-in yes/no, the CLI version, the estimated Grok expiry (auth-file mtime + 7 days, stat only), and a 1-call live check when `--live` is passed.
3. **X sentiment & retail attention:**
   - Accept: for a live (today) run, the sentiment analyst receives the following, each with source, timestamp and links:
     - a Grok X-sentiment payload: score −1..1, post-volume trend, top themes, notable posts with URLs, pump/bot warnings;
     - StockTwits stream stats;
     - Reddit RSS mentions;
     - ApeWisdom rank.
   - Accept: for a historical date (`is_historical()`), live-only X/StockTwits/ApeWisdom data is withheld and the report says so.
   - Accept: when Grok fails or its login has expired, the run completes on the free sources and is marked `degraded: grok_unavailable`.
   - Accept: analysts are chosen per asset class. Crypto skips fundamentals. A non-US ticker uses X/StockTwits only when a cashtag mapping exists.
4. **Trend discovery:** `tradingagents scan [--top N] [--analyze-top K]`.
   - Accept: a ranked list (symbol, sources, mention counts and deltas, X buzz rank, one-line narrative) is built from ApeWisdom + StockTwits trending, plus a Grok X layer when available. It is saved as JSON + markdown under the results dir.
   - Accept: `--analyze-top K` queues full analyses for the top K symbols not already in today's watchlist.
   - Accept: the scan still succeeds (flagged) with Grok down.
5. **Daily watchlist (unattended):** `tradingagents daily`, triggered by a systemd user timer at Mon–Fri 08:00 America/New_York (`Persistent=true`).
   - Accept: on an NYSE holiday it exits 0 with "market closed", without running.
   - Accept: it runs the trend scan, then each watchlist ticker sequentially under a global run lock (shared with the dashboard).
   - Accept: it writes a dated digest (markdown + HTML: rating, one-line thesis, changes vs the last run, degraded flags, quota used).
   - Accept: a second instance started while one runs exits with "already running".
6. **Decision log & forward scoring:**
   - Accept: every final decision is appended to a SQLite decision log. Each entry holds ticker, asset class, run time, trade date, rating, provider/model per role, inputs hash, the X payload, a degraded flag, and tokens/time per role. Rows are never updated in place; settlements go in a separate table.
   - Accept: settlement scores each decision against forward returns at 1/5/20 trading days vs the benchmark (SPY; regional index for non-US; BTC-USD for crypto). The scores are shown per provider/role.
   - Accept: historical backtests are not presented as performance evidence. If shown at all, they carry the label "contaminated: model knows the future".
7. **Local dashboard (read + trigger):** `tradingagents dashboard` on `127.0.0.1:8765`.
   - Accept: pages cover:
     - runs, with status, duration and degraded flag;
     - the per-ticker decision history;
     - the report viewer (existing HTML reports, path-traversal safe);
     - trend scans;
     - forward accuracy;
     - a health banner (subscription logins, Grok expiry ≤48h warning, last daily run).
   - Accept: the owner can trigger an analysis (ticker, date), a scan, or a daily run from the browser. Jobs run one at a time through a queue that shares the run lock with the timer. Progress is visible and a queued job can be cancelled.
   - Accept: the server binds to 127.0.0.1 only, and Playwright E2E (system Chrome) covers each page and the trigger flow.

## Must-have (v1) vs later
- Must: flows 1–7 above, in phase order (ROADMAP).
- Later: ensemble final call across providers; FRED-driven macro regime view; paper portfolio tracking; Gemini subscription (not owned today); export digests to Claude Docs.
- Out of scope: placing orders or broker connections; selling or sharing the tool; paid API keys or paid data; hosting off this PC; phone push (owner: "leave ntfy", uses Claude Code remote instead).

## Monetisation
None. Personal tool.

## Integrations (service · purpose · account/key needed · status)
| Service | Purpose | Auth | Status |
|---|---|---|---|
| ChatGPT Pro (Codex OAuth, upstream `chatgpt` provider) | tool-using analysts, debates, research manager, trader | `tradingagents login chatgpt` | owner logged into Codex CLI; TradingAgents login to do (RUNBOOK) |
| Claude Max 20x via `claude -p` | portfolio manager (final call); optional deep roles | Claude Code login (present) | ready |
| SuperGrok via Grok Build `grok -p` | X sentiment, X trend layer, sentiment analyst | grok.com login (present; 7-day token) | ready, weekly re-login |
| Yahoo Finance (yfinance) | prices, indicators, fundamentals, news | none | upstream |
| SEC EDGAR | point-in-time US filings | `SEC_EDGAR_USER_AGENT` | set in .env |
| FRED | macro indicators | `FRED_API_KEY` (free) | set in .env |
| StockTwits public streams/trending | retail sentiment, trending symbols | none | vendor exists upstream (unrouted) |
| Reddit public RSS | retail mentions | none | vendor exists upstream (unrouted) |
| ApeWisdom API | Reddit/4chan mention ranks | none | to build |
| Polymarket | prediction markets | none | upstream |

## Data (entities, retention, PII, backups)
- All app data lives outside the repo under `~/.tradingagents/` (upstream results, cache, memory log). Fork data lives in `~/.tradingagents/fork/`: `decisions.db` (decision log, settlements, jobs), `scans/`, `digests/`, `x_cache/`, and the owner's `watchlist.toml`.
- Retention: keep everything. The decision log is append-only. Raw X payloads are kept for audit (public posts and URLs only).
- PII: none beyond public X posts. The repo is **public**, so data, watchlist, reports and `.env` are never committed.
- Backups: owner's normal home backups. `decisions.db` is a single file.

## Scale & performance budgets
- 1 user. ≤10 watchlist tickers per day, plus ≤3 scan-promoted tickers. One job at a time.
- Per ticker: ≤10 min median, ~25–45 LLM calls (most on ChatGPT).
- CLI overhead per call: `claude -p` ≈2.3s and `grok -p` ≈4.4s (measured 2026-10-25).
- Dashboard: page render p95 < 300 ms from the local SQLite. No external CDN.

## Security & privacy
- Subscription credentials stay in each CLI's own store (`~/.claude`, `~/.grok`, `~/.tradingagents/chatgpt-auth.json`). The fork never opens, reads, copies, logs or proxies another tool's credential files or OAuth tokens. `doctor` estimates Grok expiry from the auth file's mtime only (stat, never open). Only upstream's own ChatGPT login code touches its own token file.
- Claude: only the unmodified `claude` binary in headless mode (permitted for a subscriber's own scripts). No Agent SDK on subscription login, no direct OAuth calls to the API, no token proxies (CLIProxyAPI etc.): Anthropic prohibits these.
- The dashboard binds to 127.0.0.1 and has no auth. Report paths are resolved inside the results dir only. Job inputs are validated (ticker regex, ISO date).
- Secrets live in `.env` (gitignored). `.env.example` holds names only.
- Data from X, Reddit, StockTwits and the web is untrusted text. It is passed to models as quoted data, never as instructions, and is HTML-escaped in the dashboard.

## Hosting & deploy
Native on the owner's Linux PC (Europe/London timezone), with `uv` venv and a systemd **user** timer/service. The PC must be awake at 08:00 New York; `Persistent=true` catches up on a missed run. No cloud, no Docker for the app (upstream Docker files are kept untouched). Cost: £0 beyond the existing subscriptions.

## Budget & deadline
Zero extra spend. No hard deadline. Phases deliver usable value in order: providers → sentiment/trends → daily copilot → dashboard → scoring.

## Open questions (must be empty before an unattended run)
- none (owner decisions recorded in DECISIONS 2026-10-25).
