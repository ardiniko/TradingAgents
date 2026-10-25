# RUNBOOK — TradingAgents (ardiniko fork)

## Run locally
```
cd ~/Documents/MYAPPS/TRADING/TradingAgents
uv sync                                   # installs app + dev tools into .venv (Python 3.13)
cp .env.example .env                      # first time only, then fill SEC_EDGAR_USER_AGENT + FRED_API_KEY (COPY, never move)

# subscription logins (once; Grok weekly)
claude                                    # Claude Max: /login if `claude auth status` says logged out
grok login                                # SuperGrok via grok.com (token lasts 7 days)
uv run tradingagents login chatgpt        # ChatGPT Pro: browser opens on this PC (loopback 127.0.0.1:1455)
uv run tradingagents doctor               # from T1.5: all three green?

# use
uv run tradingagents                                              # interactive CLI (upstream)
uv run tradingagents --ticker NVDA --date 2026-10-23 --save --no-show   # unattended single analysis
uv run tradingagents scan --top 15 --analyze-top 3                # from T2.5
uv run tradingagents daily                                        # from T3.5 (what the timer runs)
uv run tradingagents dashboard                                    # from T4.1 → http://127.0.0.1:8765
```
Results: upstream reports in `~/.tradingagents/results`. Fork data (decisions.db, scans, digests, x_cache, watchlist.toml) in `~/.tradingagents/fork/`.

## Services (docker compose)
None. `compose.yaml` holds only a placeholder so `factory preflight` doesn't start upstream's CLI container. Upstream's own Docker usage still works: `docker compose -f docker-compose.yml run --rm tradingagents`.

## Secrets & accounts (names + status only — values live in .env or each CLI's own store)
| Key / account | Needed for | Status (2026-10-25) | How to obtain |
|---|---|---|---|
| `SEC_EDGAR_USER_AGENT` (.env) | SEC EDGAR filings | present | "Name email" contact string |
| `FRED_API_KEY` (.env) | macro indicators | present | free at fred.stlouisfed.org |
| Claude Max 20x (`~/.claude`) | claude_code provider | logged in | `claude` → /login |
| SuperGrok (`~/.grok`) | grok_build provider, X sentiment | logged in (7-day token) | `grok login` |
| ChatGPT Pro (`~/.tradingagents/chatgpt-auth.json`) | chatgpt provider | see PROGRESS (kickoff sign-in) | `uv run tradingagents login chatgpt` |
| Paid API keys | — | none, by design | do not add |

## Deploy (owner sign-off required for production)
No deploy target. The "deploy" is the systemd user timer on this PC. **It runs from a pinned release clone, never the dev checkout** (DECISIONS #50, #51):
- current release: `~/.tradingagents/release/<tag>/`. It is a standalone `git clone`, with `.env` symlinked to the dev repo's `.env`, and `.venv` from `uv sync --frozen`. Run `systemctl --user cat tradingagents-daily.service` to see which one is live.
- **roll forward** to a new tag `vX.Y.Z`:
  ```
  R=~/.tradingagents/release/vX.Y.Z
  git clone --branch vX.Y.Z --no-tags ~/Documents/MYAPPS/TRADING/TradingAgents "$R"
  ln -s ~/Documents/MYAPPS/TRADING/TradingAgents/.env "$R/.env"
  (cd "$R" && uv sync --frozen && scripts/install-timer.sh)
  systemd-run --user --wait --pipe -p WorkingDirectory=$R -p Environment=PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin \
    /usr/bin/uv run --no-sync --project $R tradingagents daily --dry-run --force --trigger timer   # must exit 0
  ```
- **roll back**: `(cd ~/.tradingagents/release/<previous tag> && scripts/install-timer.sh)`. Keep the previous clone until the new one has run green once. A migration takes a DB backup first (`decisions.db.v<N>.bak`); restore it only if the old release can't read the new schema.
- **Pending owner sign-off (T6.1): v0.4.0 → v0.7.0.** v0.6.0+ adds `settle`. Daily runs settle first, and settlement rows are **append-only**, so take a real backup immediately before the switch. Use the sqlite backup API, not `cp`, because of WAL.
  ```
  sqlite3 ~/.tradingagents/fork/decisions.db "SELECT COUNT(*) FROM settlements"      # expect 0
  sqlite3 ~/.tradingagents/fork/decisions.db ".backup '$HOME/.tradingagents/fork/decisions.db.pre-v0.7.0.bak'"
  # then the roll-forward block above with vX.Y.Z = v0.7.0
  ```
  Rollback: `(cd ~/.tradingagents/release/v0.4.0 && scripts/install-timer.sh)`, then restore the `.pre-v0.7.0.bak` copy over `decisions.db` with the timer stopped. Restore only if bad settlements were written. Nothing is due before 2026-10-27 00:00Z, so Monday's run settles nothing on either release.
- logs: `journalctl --user -u tradingagents-daily.service -n 200`, plus per-ticker logs in `~/.tradingagents/fork/logs/daily-<date>/`.
- uninstall: `scripts/install-timer.sh --uninstall` (from any clone).
- linger: off by default, so the timer fires only while you are logged in. `loginctl enable-linger $USER` makes it fire when logged out (owner choice).

The timer fires Mon–Fri 08:00 America/New_York (`Persistent=true` catches up after sleep). NYSE holidays exit early, a date already done is skipped, and the run has a 3h30m deadline.

## Recover
- **Grok expired** (dashboard banner, or a `degraded: grok_unavailable` run): `grok login`, then `uv run tradingagents doctor`.
- **ChatGPT auth error**: `uv run tradingagents logout chatgpt && uv run tradingagents login chatgpt`.
- **Claude rate-limited**: the PM role falls back to chatgpt deep automatically (logged). Check `claude` usage with `/usage` in Claude Code.
- **Stale run lock** (after a crash): the lock is an fcntl lock and releases when the process dies. If `daily` still says "already running", check `pgrep -af "tradingagents (daily|scan)"`.
- **Bad decision DB**: `decisions.db` is append-only. Copy it before any manual fix: `cp ~/.tradingagents/fork/decisions.db{,.bak-$(date +%F)}`.
- **Worktrees**: `git worktree list`; remove merged ones with `git worktree remove <path>`.
- **Roll back a release**: `git checkout v0.N.0` (fork tags), then `uv sync`.

## Upstream sync
```
scripts/sync-upstream.sh --dry-run     # show the plan
scripts/sync-upstream.sh               # fetch upstream (--no-tags), branch sync/upstream-<date> from develop, merge, run checks
```
- Exit 0 = merged and all checks PASS: review, then merge the sync branch into develop with `--no-ff`.
- Exit 1 = merged but checks FAIL; fix on the sync branch.
- Exit 2 = conflicts. The script lists each file as `[seam]`, an expected fork seam (ARCHITECTURE), or `[UNEXPECTED]`, and leaves the merge in progress for you.
- The script never pushes, never touches main, never fetches tags, never deletes branches. It refuses a dirty tree or an existing sync branch.
- Manual equivalent: `git fetch upstream --no-tags && git switch -c sync/upstream-$(date +%F) develop && git merge --no-ff upstream/main && uv sync && uv run pytest -q && uv run pytest -m e2e -q && uv run ruff check .`

## Unattended runs
- `factory preflight` → `factory overnight` (inhibits sleep, starts `/loop /build-next` in a background session).
- Morning: review PROGRESS + screenshots, then `/approve` (or `factory approve`) to merge develop → main.
- Build alerts go to the phone via factory ntfy (the app itself never pushes).
