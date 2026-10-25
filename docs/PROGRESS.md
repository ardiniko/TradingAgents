# PROGRESS — TradingAgents (ardiniko fork)
_One line per event, latest first. A fresh session resumes from this + ROADMAP + MISTAKES._

## Now
- Phase: 0 (baseline) on `phase/0-baseline` · Next: T0.3 (builder running), then the phase gate · Blockers: none.
  - Owner-only: T3.7 (enable the timer), plus workspace trust for `factory overnight` (run `claude` in the repo once and accept).

## Log (latest first)
- 2026-10-25 T0.1 merged: autouse `_cli_sandbox` blocks real claude/grok/codex (RealCLIBlocked), fakes in tests/fork/fakes (FAKE_CLI_SCRIPT, FAKE_CLI_LOG; error fixtures are guessed wording, not measured), full 1379 passed + e2e green → v0.0.3.
- 2026-10-25 T0.2 merged: offline CLI E2E (3 tests, scripted model + vendor fixtures), full + e2e green → v0.0.2. Stop gate e2e no longer red.
- 2026-10-25 T0.4 merged (FORK.md), full suite green → v0.0.1. T0.1–T0.3 builders still running.
- 2026-10-25 Kickoff complete. Docs written. Factory wiring verified (fast checks on .py and non-.py files; full suite green via uv, 1361 passed). Branches main → develop → phase/0-baseline. GitHub Actions disabled on the fork. Remote `upstream` added with `--no-tags`.
- 2026-10-25 Critic round (advisor): PASS WITH FIXES. The owner accepted every recommendation except the dashboard: read + trigger runs instead of read-only (DECISIONS #17–#26).
- 2026-10-25 Probes: isolated `claude -p` uses 1.1k tokens/2.3s; `grok -p` takes 4.4s; Grok subscription has X search tools (DECISIONS #9).
- 2026-10-25 Research: 15 scouts (code layout, provider policy, proxies, LangChain wrappers, trend data, upstream PRs). Upstream PR #1564 chosen as the claude_code base.
- 2026-10-25 Cloned ardiniko/TradingAgents (== upstream v0.7.0). Baseline: 1361 passed, 1 skipped, ruff clean.
