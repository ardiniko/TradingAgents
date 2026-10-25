# Probe 2026-10-25 · Grok config isolation (T2.10, gate-2 must-fix #3)

Goal: stop `grok` (X fetch, scan X-buzz, plain `grok_build` calls) from loading the owner's
`~/.claude` settings/agents, user plugins and hooks, `config.toml` and MCP declarations.
Path taken: **isolation works** (no `unavailable: mcp_declared` fallback needed).

Method: `HOME` and `GROK_HOME` = fresh temp dir (`GROK_HOME=<tmp>/.grok`), whose `.grok/`
holds one symlink `auth.json` -> `$GROK_HOME|~/.grok/auth.json`. The fork never opens the
target (MISTAKES #4); grok does. Env also keeps the `XAI_*` scrub and the `GROK_*` compat
switches (MEMORY=0, `{CLAUDE,CURSOR}_{AGENTS,HOOKS,MCPS,RULES,SKILLS}_ENABLED=0`), plus
`GROK_DISABLE_AUTOUPDATER=1`. grok 1.0.70, `grok inspect` from an empty cwd, no model call.

## `grok inspect` before / after (counts only)

| Section | Before (switches only) | After (isolated HOME + GROK_HOME) |
|---|---|---|
| Project instructions | 1 (`~/.claude/CLAUDE.md`, disabled by switch) | none |
| Permission rules | 49 loaded from `~/.claude/settings.json` | 0 loaded |
| Skills | 35 (user/plugin ones `[disabled]`) | none (not even bundled) |
| Agents | 9 (builtin 3 + user scout, tester, advisor, Explore, Plan, builder) | 3 (builtin only) |
| Plugins | 2 (factory-guard with hooks, frontend-design) | none |
| MCP servers | none | none |
| Hooks | 1 (plugin factory-guard) | none |
| Config sources (user) | `config.toml` etc. present | none |
| Harness compat | switches OFF (env) | switches OFF (env) |

`grok mcp list`-style MCP: none declared on this machine in either case; isolation also removes
any that a user would add later (`~/.claude.json`, `$GROK_HOME` MCP, plugin-provided).
Side effect: grok writes `docs/` into the temp `.grok/` on start; the dir is deleted after the run.

## Live outcomes (budget: 2 X fetches, used 1, plus 1 tiny plain call)

- X fetch, NVDA, `uv run pytest -m integration tests/integration/test_x_live.py`: status `ok`,
  auth worked through the symlink, completed calls `x_keyword_search` x2 + `x_semantic_search` x1,
  `foreign_tools=[]`, 130 s wall, 27 382 total tokens.
- Plain `grok_build` call (sentiment-role path, `--tools ""`, "reply pong"): ok, 14 344 tokens.
  The sentiment role therefore uses the same isolation (`ChatGrokBuild._run` -> `isolated_env`).
- Real `~/.grok/auth.json` stat (inode, mtime) unchanged across both runs; no process left behind.
- Residual: if grok refreshed the token during a run and replaced the symlink with a real file,
  the refresh would land in the deleted temp dir. `isolated_env` logs that case (category only,
  no content). Not observed; the health snapshot already flags a Grok expiry within 48 h.

## Self-update

grok is a managed install: `~/.local/bin/grok -> ~/.grok/bin/grok -> ../downloads/grok-<ver>-<arch>`;
the link was swapped on 2026-10-25 01:52 (the 1.0.70 download). `grok update [--check|--version|
--force-reinstall]` exists (not run). Update checks are suppressible by `--no-auto-update`,
`GROK_DISABLE_AUTOUPDATER=1` or `[cli] auto_update=false`; the child env now sets the variable.
So the binary can be replaced between runs by a manual or interactive update, which is why the
`TESTED_GROK_VERSION` pin cache is keyed on `(path, st_ino, st_mtime_ns)` of the resolved binary
(`os.stat` follows the symlink chain, so a new download file is a new inode).
