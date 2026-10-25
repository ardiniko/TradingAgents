# FORK.md: ardiniko/TradingAgents

Entry point for this fork. The upstream README (`README.md`) is unchanged and describes the original project. Read this file first, then the docs it links.

## Purpose

A personal research copilot built on [TauricResearch/TradingAgents](https://github.com/TauricResearch/TradingAgents) v0.7.0. It runs only on the owner's subscriptions (ChatGPT Pro, Claude Max, SuperGrok). It adds X and retail trend intelligence, a daily watchlist run, a SQLite decision log and a local dashboard.

**It never places trades.** It produces research and ratings for a human to read. There is no brokerage integration and none is planned. See [docs/SPEC.md](docs/SPEC.md).

Fork version: `FORK_VERSION` (upstream's `tradingagents.__version__` is left alone).

## Subscriptions only

Three logins, done once on the host (Grok weekly):

```bash
claude                                  # Claude Max: /login if `claude auth status` says logged out
grok login                              # SuperGrok via grok.com; the token lasts 7 days, so repeat weekly
uv run tradingagents login chatgpt      # ChatGPT Pro: a browser opens on this PC (loopback 127.0.0.1:1455)
uv run tradingagents doctor             # checks all three (planned, T1.5)
```

Rule: **subscriptions only. Never API keys, never token proxies (CLIProxyAPI and similar), never the Agent SDK on a subscription login.**

- Claude goes through the unmodified `claude -p` CLI.
- Grok goes through `grok -p`.
- GPT goes through upstream's `chatgpt` provider (Codex OAuth).
- Upstream provider API keys stay commented out in `.env.example`.
- Each CLI owns its credentials. The fork passes no tokens and stores none.

Details and recovery steps: [docs/RUNBOOK.md](docs/RUNBOOK.md).

## Where fork code lives

| What | Where |
|---|---|
| Fork code | `tradingagents/fork/` |
| Fork unit tests | `tests/fork/` |
| Offline E2E | `tests/e2e/` |
| Scripts and probes | `scripts/`, `docs/probes/` |
| User data (never committed) | `~/.tradingagents/` (results) and `~/.tradingagents/fork/` (decisions.db, scans, digests) |

The repo is public. Keep personal data and credentials out of it.

Upstream files are edited only at the named seams in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) ("Upstream seams"). Anything else goes in `tradingagents/fork/`.

## Upstream sync policy

- Remote `upstream` points at TauricResearch/TradingAgents and is added with `--no-tags`. Never fetch upstream tags, because fork tags are `vX.Y.0` and would collide.
- Sync happens on a branch cut from `develop`, never straight into `main`:

```bash
git fetch upstream --no-tags
git switch -c sync/upstream-$(date +%F) develop
git merge upstream/main          # conflicts expected only at the seams listed in ARCHITECTURE
uv sync && factory check full && factory check e2e
```

- Resolve conflicts at the seams only. If a conflict appears elsewhere, an upstream file was edited that should not have been; fix that in the fork.
- Merge the sync branch into `develop` only when the full suite and E2E are green. `main` moves by owner approval.
- Automated sync is planned (T5.4). Until then the steps above are run by hand.

## Status

Current phase and task state: [docs/ROADMAP.md](docs/ROADMAP.md) (status per task) and [docs/PROGRESS.md](docs/PROGRESS.md) (latest events). Phase 0 (baseline and offline harness) is active.

Commands that do not exist yet are marked "(planned, T<id>)" wherever they appear. As of Phase 0 only upstream's own CLI works: `uv run tradingagents`.

## Docs

| Doc | Contents |
|---|---|
| [docs/SPEC.md](docs/SPEC.md) | What the fork does and does not do |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Stack, role map, upstream seams, schema, security model |
| [docs/ROADMAP.md](docs/ROADMAP.md) | Phases, tasks, acceptance criteria |
| [docs/RUNBOOK.md](docs/RUNBOOK.md) | Setup, logins, daily operation, recovery, upstream sync |
| [docs/TESTING.md](docs/TESTING.md) | Test layers, sandbox, E2E, live (integration) tests |
| [docs/DECISIONS.md](docs/DECISIONS.md) | Numbered decisions and their reasons |
| [docs/MISTAKES.md](docs/MISTAKES.md) | Failures and the rules that prevent them |
| [docs/CHANGELOG.md](docs/CHANGELOG.md) | Release notes |
