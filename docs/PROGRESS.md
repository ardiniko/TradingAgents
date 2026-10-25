# PROGRESS — TradingAgents (ardiniko fork)
_One line per event, latest first. A fresh session resumes from this + ROADMAP + MISTAKES._

## Now
- Phase: 1 (subscriptions) on `phase/1-subscriptions` · Next: T1.6 + T1.8 (parallel), then T1.7 live smoke, then gate · Blockers: none.
  - Owner-only: T3.7 (enable the timer), plus workspace trust for `factory overnight` (run `claude` in the repo once and accept).

## Log (latest first)
- 2026-10-25 T1.5 merged: `tradingagents doctor` (+--json, --live). It found grok in API-key mode because empty API-key lines in .env reached the environment. Those lines are now commented, and doctor shows chatgpt/claude/grok all OK, Grok expiry ≈2026-11-01. Added T1.8 (subscription-only env guard), MISTAKES #21. Full + e2e green → v0.1.5.
- 2026-10-25 T1.4 merged: ChatGrokBuild via `grok --prompt-file … --output-format json --tools ""` (`-p` cannot combine with --prompt-file), typed errors, 6-key usage on AIMessage. Live: ~3.2–3.9s, ~18–19k tokens per call; --system-prompt-override saves only ~6%, so it's off. Full + e2e green → v0.1.4.
- 2026-10-25 T1.3 merged: seam +4/-1 in claude_code_client.py (extra_args, env); fork/providers/claude_args.py adds the isolation flags, env scrub and typed errors (rc + category only). Live haiku: 548–555 cache-creation tokens. Registry still points claude_code at the plain PR client; T1.6 rewires it. Full + e2e green → v0.1.3. Note: one `factory check full` printed "skipped: no code yet" while builders were active (git read race); the rerun was green.
- 2026-10-25 T1.2 merged: 13 roles, TOOL_ROLES = market/news/fundamentals (turn.py:26 is the only bind_tools call), registry with a lazy grok_build stub, factory.py hook replacing the final raise. Upstream diff +31/-14 across 3 files. Full 1491 passed + e2e green → v0.1.2. Note: the builder edited factory.py via heredoc, against the Edit/Write habit (diff fine). Checkpoint-signature follow-up folded into T1.6.
- 2026-10-25 T1.1 merged: PR #1564 cherry-picked clean (head c087e7f, no conflicts; its trailers stripped). It has no extension point for extra args or env, so T1.3 gets a minimal seam (DECISIONS #36). bind_tools emulation is always on, so T1.2 must reject tool roles. Full 1448 passed + e2e green → v0.1.1. The fetched ref pr-1564 stays in place; the owner may remove it (guard reserves branch removal for the owner).
- 2026-10-25 Phase 0 gate PASS (round 2b, advisor) → v0.1.0 tagged, merged to develop. Next: Phase 1 on phase/1-subscriptions, starting T1.1.
- 2026-10-25 T0.6 merged: guard inspects every argv/shell token with the passed env PATH; wraps os.exec*/spawn*/posix_spawn/pty.spawn; per-test CLAUDE_CONFIG_DIR + GROK_HOME (doc 05-configuration.md); 6-key grok usage. Full 1425 passed + e2e green → v0.0.6.
- 2026-10-25 T0.5 merged: probe drops the allowlist call, 33-name denylist, aborts on "names no tool", refuses overwrite (--suffix), errors as rc+category only. Full 1400 passed + e2e green → v0.0.5.
- 2026-10-25 Phase 0 gate round 1: tester 5/5 pass; advisor PASS WITH FIXES (5 must-fixes) → added T0.5 (probe safety) and T0.6 (sandbox bypasses + grok fixture shape); MISTAKES #19–#20, DECISIONS #33–#34; T3.5 must pass --analysts.
- 2026-10-25 T0.3 merged: probe script + docs/probes/2026-10-25.md. The Grok X allowlist failed; a denylist + streaming-json works (≈50s, 38k tokens). T2.1 tightened, MISTAKES #13/#14/#17/#18, DECISIONS #31–#32. The builder exceeded the live-call budget (≈$0.9 notional quota). Full + e2e green → v0.0.4. Phase 0 tasks all done.
- 2026-10-25 T0.1 merged: autouse `_cli_sandbox` blocks real claude/grok/codex (RealCLIBlocked), fakes in tests/fork/fakes (FAKE_CLI_SCRIPT, FAKE_CLI_LOG; error fixtures are guessed wording, not measured), full 1379 passed + e2e green → v0.0.3.
- 2026-10-25 T0.2 merged: offline CLI E2E (3 tests, scripted model + vendor fixtures), full + e2e green → v0.0.2. Stop gate e2e no longer red.
- 2026-10-25 T0.4 merged (FORK.md), full suite green → v0.0.1. T0.1–T0.3 builders still running.
- 2026-10-25 Kickoff complete. Docs written. Factory wiring verified (fast checks on .py and non-.py files; full suite green via uv, 1361 passed). Branches main → develop → phase/0-baseline. GitHub Actions disabled on the fork. Remote `upstream` added with `--no-tags`.
- 2026-10-25 Critic round (advisor): PASS WITH FIXES. The owner accepted every recommendation except the dashboard: read + trigger runs instead of read-only (DECISIONS #17–#26).
- 2026-10-25 Probes: isolated `claude -p` uses 1.1k tokens/2.3s; `grok -p` takes 4.4s; Grok subscription has X search tools (DECISIONS #9).
- 2026-10-25 Research: 15 scouts (code layout, provider policy, proxies, LangChain wrappers, trend data, upstream PRs). Upstream PR #1564 chosen as the claude_code base.
- 2026-10-25 Cloned ardiniko/TradingAgents (== upstream v0.7.0). Baseline: 1361 passed, 1 skipped, ruff clean.
