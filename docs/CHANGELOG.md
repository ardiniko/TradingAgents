# Changelog (fork)
All notable changes to the ardiniko fork. Format: Keep a Changelog · Versioning: SemVer on `FORK_VERSION` (patch per merged task, minor + tag per phase).
Upstream's own history stays in `/CHANGELOG.md` (untouched for merges); this fork is based on upstream v0.7.0.

## [Unreleased]
- T5.9 Non-US benchmark entry close searched forward from the own entry bar, never a pre-entry bar (v0.6.1)

## [0.6.0] - 2026-10-25 · Phase 5: Forward scoring, A/B & upstream sync (gate passed; no code change vs 0.5.0)

## [0.5.0] - 2026-10-25 · Phase 4: Local dashboard (read + trigger) — includes all work since v0.4.0 (Phase 5 code was gated separately in 0.6.0)
- T5.8 Crypto entry bar + non-US forward entry close · T4.13 Orphan recovery under the run lock (v0.4.4)
- T4.10 Jobs gated off by default + process-safety fixes · T5.7 Accuracy attribution, paired A/B, shadow isolation, recorder order · T4.12 Chart error/stale states · runs list counts main decisions only (v0.4.3)
- T5.6 Honest settlement timing (entry after decided_at, exact dates, future as_of → exit 2, Hold band base×√h) · T4.11 Aligned-table CSP fix, cache-only ticker detail, symbol validation (v0.4.2)
- T4.9 Real-data fixes (resolvable report links, styled no-report page, integration-test isolation, deadline clock from run start) · T5.5 Self-benchmark → CASH (v0.4.1)

## [0.4.0] - 2026-10-25 · Phase 3: Daily copilot (unattended)
- T4.8 Home + cross-page polish: get_conn cross-thread fix (320-request stress test), health_banner, real sparklines, digest route, worker at boot, screenshots opt-in, WCAG AA palette (v0.3.5, phase/4)
- T3.8 Daily robustness: SIGTERM cleanup, per-day idempotency, deadline (--deadline-min), stale reap, timer lock wait, group kill after exit (v0.3.4)
- T3.9 CLI safety (no traceback locals, SIGTERM in the analysis CLI), DB backup before migration, release-worktree unit + installer preflight (v0.3.3)
- T2.12 Usage failures for non-ok X fetches; ANTHROPIC_/CLAUDE_CODE_USE_ prefix scrub; single grok version check (v0.3.2)
- T2.11 Grok refresh-in-isolation restore (os.replace) + doctor/health warning (v0.3.1)

## [0.3.0] - 2026-10-25 · Phase 2: X sentiment & trend discovery (released on the integration line with Phase 3 work to date, DECISIONS #46)
- T3.6 Measured lean budget (live daily, docs/probes/2026-10-25-daily-live.md) · T3.7 Daily timer enabled · T4.6 Ticker deep-dive with price chart (phase/4) (v0.2.20)
- T4.5 Job queue + trigger runs from the browser (phase/4) · T5.2 Accuracy page · T5.3 Shadow A/B for the final call (phase/5) (v0.2.19)
- T5.1 Settlement engine + tradingagents settle (v0.2.18, on phase/5-scoring)
- T5.4 Upstream sync script (v0.2.17, on phase/5-scoring)
- T2.10 Gate-2 fix: Grok isolation (temp HOME with auth symlink), strict tool-call check, inode-keyed version cache, retail quoting, process-group kill (v0.2.16)
- T4.2 Runs/run detail/ticker history · T4.3 Report viewer · T4.4 Scans + health pages · T4.7 Usage + quota page (on phase/4-dashboard)
- T3.5 tradingagents daily + watchlist + digest + lean profile (v0.2.15)
- T2.9 Gate-2 fix: complete usage accounting (X fetch + structured retries) + report_note hardening (v0.2.14)
- T4.1 Dashboard skeleton + dark terminal design system + pytest-playwright (v0.2.13, on phase/4-dashboard)
- T3.2 Record every analysis into the decision DB (v0.2.12)
- T3.3 Health snapshot (doctor-before-daily) (v0.2.11)
- T3.1 Decision-log store (SQLite, append-only) (v0.2.10)
- T3.4 systemd user timer + installer (v0.2.9)
- T2.8 Scan/X consolidation + unknown asset class (v0.2.8)
- T2.5 tradingagents scan + global run lock (v0.2.7)
- T2.7 X fetch live verification + T2.1 leftovers (v0.2.6)
- T2.3 Sentiment analyst hook + degraded flags (v0.2.5)
- T2.1 X sentiment fetch via Grok (v0.2.4)
- T2.4 Analysts chosen per asset class (v0.2.3)
- T2.2 Free retail sources: ApeWisdom + StockTwits + Reddit RSS + cashtag mapping (v0.2.2)
- T2.6 Phase 1 should-fixes: doctor grok probes isolated + ChatGPT retries pinned (v0.2.1)

## [0.2.0] - 2026-10-25 · Phase 1: Subscription providers & role map
- T1.13 Gate fix: live smoke passes for real (v0.1.13)
- T1.11 Gate fix: doctor tells subscription from API-billed login (v0.1.12)
- T1.12 Gate fix: CLI provider hardening (v0.1.11)
- T1.10 Gate fix: ChatGPT errors trigger fallback (v0.1.10)
- T1.7 Live smoke: one real analysis on the three subscriptions (v0.1.9)
- Fork defaults in .env.example: TRADINGAGENTS_FORK=1 + chatgpt tier provider/models
- T1.9 Fork usage on the CLI path (stream_run) (v0.1.8)
- T1.6 Fallback chain + per-role usage accounting (v0.1.7)
- T1.8 Subscription-only env guard for the CLI providers (v0.1.6)
- T1.5 Fork CLI group + tradingagents doctor (v0.1.5)
- T1.4 grok_build provider (text + JSON schema, no tools) (v0.1.4)
- T1.3 claude_code isolation args + error mapping (v0.1.3)
- T1.2 Role map, llm_for(role) seam, capability validation, fork provider registry (v0.1.2)
- T1.1 Cherry-pick upstream PR #1564 (claude_code provider) unchanged (v0.1.1)

## [0.1.0] - 2026-10-25 · Phase 0: Baseline & offline harness
- T0.6 Gate fix: close sandbox bypasses + measured grok fake shape (v0.0.6)
- T0.5 Gate fix: probe script safe to rerun (v0.0.5)
- T0.3 Subscription probe script + recorded numbers (v0.0.4)
- T0.1 PATH sandbox + fake subscription CLIs (v0.0.3)
- T0.2 Offline E2E of one analysis run (v0.0.2)
- T0.4 FORK.md entry point (v0.0.1)
- Kickoff: factory docs, uv lock + dev dependency group, Python 3.13 pin, fast-check scripts, placeholder compose.yaml, `.env.example` keys commented for subscription-only use (v0.0.0)
