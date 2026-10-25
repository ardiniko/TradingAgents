# TESTING — TradingAgents (ardiniko fork)

## Commands (mirrors .claude/factory.json)
| Check | Command | When |
|---|---|---|
| fast | `scripts/ruff-file.sh imports FILE` → `scripts/ruff-file.sh lint FILE` → `scripts/related-tests.sh FILE` | every edit (PostToolUse hook) |
| full | `uv run --quiet pytest -q --no-header -p no:cacheprovider` (unit + fork tests; excludes `integration` and, from T0.2, `e2e`) | after each merge; builder Stop hook |
| e2e | `uv run --quiet pytest -m e2e -q --no-header -p no:cacheprovider` (offline CLI E2E; from T4.1 it also runs the web E2E with pytest-playwright + system Chrome) | Stop hook gate, phase gate |
| live (manual) | `uv run pytest -m integration` (real subscriptions, a few cents of quota) | T0.3, T1.7, T3.6, and when the owner asks. Never in hooks |
| lint all | `uv run ruff check .` | before a phase gate |

Baseline 2026-10-25: 1361 passed, 1 skipped (`langchain_aws` optional), 1 deselected (integration), ~20s under uv.
Gate-2 evidence at 2fd0421 (2026-10-25): full 1993 passed / 1 skipped / 25 deselected (exit 0); e2e 19 passed (exit 0); ruff clean (exit 0).
The e2e check is red until T0.2 lands (no e2e tests collected); this is expected at kickoff.

## Strategy
- Test-first from SPEC/ROADMAP `Accept:` lines; each maps to ≥1 test named after the task (`tests/fork/test_<area>.py`).
- **Unit**: upstream conventions apply.
  - The autouse `_no_network` fixture blocks sockets; dummy API keys and an isolated config are in place.
  - LLMs are mocked by monkeypatching `create_llm_client`.
  - Fork tests add the PATH sandbox (T0.1): fake `claude`/`grok`/`codex` that record argv/stdin and replay canned JSON.
- **CLI E2E (offline)** in `tests/e2e/`:
  - drives the real Typer entry point through the full LangGraph run;
  - a scripted tool-calling fake chat model stands in for chatgpt, and the fake CLIs stand in for claude_code/grok_build;
  - recorded vendor fixtures in `tests/e2e/fixtures/`;
  - asserts the report tree, `complete_report.html`, the rating, and the decision-log rows (from Phase 3).
- **Web E2E** (Phase 4) in `tests/e2e/web/`:
  - pytest-playwright with `--browser-channel chrome`, headless, against `tradingagents dashboard` on a free port with a seeded tmp DB;
  - screenshots of key screens → `docs/screenshots/phase-<n>/`.
  - Never `playwright install chrome` (system Chrome at `/opt/google/chrome/chrome`).
- **Integration (live)**: `-m integration`; skipped automatically when the relevant login is missing (`tradingagents doctor --json`).
- **Look-ahead tests**: every live-only data source has a test proving it is withheld for a historical `trade_date`.
- **Security tests**: dashboard path traversal, XSS autoescape, Origin/Host check on POST, input validation, no token-like strings in `doctor` output or logs.

## E2E flows covered
| Flow | Spec file | Screens captured |
|---|---|---|
| On-demand analysis (offline, upstream role map) | tests/e2e/test_analysis_e2e.py (T0.2) | — |
| Analysis on the fork role map (3 providers, fakes) | tests/e2e/test_role_map_e2e.py (T1.6) | — |
| Sentiment with X + retail, degraded path | tests/e2e/test_sentiment_e2e.py (T2.3) | — |
| Crypto analysis without fundamentals | tests/e2e/test_crypto_e2e.py (T2.4) | — |
| Decision recorded | tests/e2e/test_recording_e2e.py (T3.2) | — |
| Dashboard home / runs / reports / scans+health / jobs / accuracy | tests/e2e/web/test_*.py (T4.1–T5.2) | home, runs, run, ticker, report, scans, health, jobs, accuracy |

## Flaky policy
Re-run once; if it then passes, label it flaky in MISTAKES with evidence and fix it within the phase. Never weaken an assertion to get green.
