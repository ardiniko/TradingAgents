# Live daily run — 2026-10-25 (T3.6 measured budget, T3.7 evidence, gate-2 analyze-top evidence)

- Command: `uv run tradingagents daily --force --analyze-top 1 --trigger cli`
  - Run from a pinned worktree at commit 6a67dc4, against the owner's real `~/.tradingagents/fork` home and decision DB.
  - It was Sunday, so `--force` picked the previous NYSE session, **2026-10-23**. That date is historical, so the fork's live feeds (Grok X, retail) were correctly **withheld** for every ticker.
- Profile: `lean` (debate rounds 1, risk rounds 1, tool rounds 8), the default role map (DECISIONS #37), output language English.
- Result: **exit 0, `daily ok (10 analyses)`**, parent run status `ok`. Health snapshot ok; scan ok (top 15, not degraded); digest written to `~/.tradingagents/fork/digests/2026-10-23.{md,html}`.

## Wall time
- Start 07:32:33 UTC, finish 08:19:06 UTC: **46.5 min** for health + scan + 10 analyses.
- That is ≈4.4 min per ticker including the scan share, inside the SPEC budget (≤10 min median per ticker, ≤90 min per watchlist).

## Tickers (all `ok`)
SPY, QQQ, NVDA, AAPL, MSFT, TSLA, AMZN (all four analysts); BTC-USD, ETH-USD (crypto: market/social/news, no fundamentals); **ALGM**, promoted by `--analyze-top 1` from the scan. The analyze-top path ran live as a CLI child with explicit argv, language, cwd and process-group handling (gate-2 must-fix #5).

Ratings (2026-10-23): NVDA, AAPL, MSFT Overweight; SPY, QQQ, TSLA, AMZN, BTC-USD, ETH-USD, ALGM Underweight. These are model outputs and not advice.

## Usage per provider (role_calls, whole run)
| provider | calls | failures | input tokens | output tokens | wall s |
|---|---|---|---|---|---|
| chatgpt (gpt-6-luna / gpt-6.1-sol) | 146 | 0 | 819,325 | 100,799 | 2,513 |
| claude_code (opus, portfolio manager only) | 10 | 0 | 66,103 | 24,642 | 242 |
| grok_build (grok-4.7, sentiment analyst) | 10 | 0 | 193,981 | 63,464 | 990 |

- Opus is used **only for the PM**: 1 call per ticker, as the lean plan intends (DECISIONS #20).
- No fallbacks. No failures.
- No X fetch usage, because the date was historical and the fetch was withheld. A live-date run adds ≈1 X fetch per ticker (≈45k Grok tokens, 70–150 s each, DECISIONS #44).

## Timer (T3.7)
- `scripts/install-timer.sh` was run from the main checkout. `systemctl --user list-timers` shows the next run at **Mon 2026-10-26 12:00:00 GMT** (08:00 America/New_York).
- Service: `uv run --project <repo> tradingagents daily --trigger timer`.
- Linger is **off**, so the timer fires only while the owner is logged in. Enabling linger is the owner's choice: `loginctl enable-linger x`.

## systemd PATH proof (Phase 3 gate must-fix #2)
Command: `systemd-run --user --wait --pipe -p WorkingDirectory=<repo> -p Environment=PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin -p Environment=TRADINGAGENTS_NO_UPDATE_CHECK=1 /usr/bin/uv run --no-sync tradingagents doctor`. Result: exit 0.
- chatgpt: OK, logged in.
- claude: OK, `/home/x/.local/bin/claude` 2.1.310, logged in.
- grok: OK, `/home/x/.local/bin/grok` 1.0.70, logged in, estimated expiry 2026-11-01T07:39:43Z.
- overall: OK.

All three subscriptions resolve under the unit's minimal PATH; nothing depends on fish config, nvm, bun or npm-global.

## Release clone + timer (T3.10, after Phase 3 gate v0.4.0)
- Release clone: `git clone --branch v0.4.0 --no-tags <repo> ~/.tradingagents/release/v0.4.0` (standalone, so dev-repo worktree cleanup can't remove it). `.env` is a symlink to the dev repo's `.env`, and `uv sync --frozen` was run there. FORK_VERSION is 0.4.0.
- Timer reinstalled from the clone: `systemctl --user cat tradingagents-daily.service` shows `WorkingDirectory=/home/x/.tradingagents/release/v0.4.0` and `ExecStart=/usr/bin/uv run --no-sync --project /home/x/.tradingagents/release/v0.4.0 tradingagents daily --trigger timer`. Next run: Mon 2026-10-26 12:00 GMT.
- Dry-run proof under systemd: `systemd-run --user --wait --pipe -p WorkingDirectory=<release> -p Environment=PATH=… uv run --no-sync --project <release> tradingagents daily --dry-run --force --trigger timer` exited 0. It planned 9 symbols (crypto without fundamentals), lean profile, trigger timer, with env keys only.
