# TradingAgents (ardiniko fork)
Factory project. Global rules: ~/.claude/CLAUDE.md. Source of truth: `/docs` (start with docs/PROGRESS.md, docs/ROADMAP.md, docs/MISTAKES.md).
Checks and app commands: `.claude/factory.json`. Run skill: `.claude/skills/run-*` (used by `/verify`).

## Project facts (what, not how)
- Product: personal research copilot on TauricResearch/TradingAgents v0.7.0. It runs only on the owner's subscriptions (ChatGPT Pro, Claude Max via `claude -p`, SuperGrok via `grok -p`), with X/retail trend intelligence, a daily watchlist and a local dashboard. Never places trades (see docs/SPEC.md).
- Stack: Python 3.13 + uv, LangChain/LangGraph (upstream), Typer CLI, FastAPI + Jinja2 + HTMX dashboard, SQLite decision log, systemd user timer (see docs/ARCHITECTURE.md).
- Conventions specific to this codebase:
  - Fork code lives in `tradingagents/fork/`, with tests in `tests/fork/` and `tests/e2e/`. Upstream files change only at the seams in ARCHITECTURE, so upstream merges stay cheap.
  - Upstream style: ruff (line length 100, rules E/W/F/I/B/UP/C4/SIM). No `ruff format` on upstream files.
  - Tests block network (autouse `_no_network`) and real subscription CLIs (PATH sandbox). Live calls only under `-m integration`.
  - Live-only data must respect `dataflows/date_window.is_historical()`.
  - The repo is public: user data stays in `~/.tradingagents/` and is never committed.
  - The fork version is `FORK_VERSION`. Upstream's `tradingagents.__version__` is left alone.
  - Commits and PRs carry **no** attribution trailers or footers: no `Co-Authored-By`, `Claude-Session` or "Generated with Claude Code" lines (owner rule: "no noise").
