# X fetch live verification 2026-10-25 (T2.7)

grok 1.0.70, `tests/integration/test_x_live.py` (`-m integration`), NVDA, today's date. Budget 2 live calls, both spent (MISTAKES #18). No post text, tokens or emails here (MISTAKES #11, #19).

| # | wall ms | outcome | notes |
|---|---|---|---|
| L1 | about 301000 (pytest 301 s; module cap 300 s) | `unavailable: timeout` (module) | The test output line was not captured. The grok log shows xAI `at capacity` retries throughout the run window, so this is a provider-capacity case. Grok writes those retries to its own log, not stderr, so the module cannot see them on a hang and still reports `timeout`. Counted as the capacity retry trigger. |
| L2 | 68832 | `unavailable: tools_unverified` (module, before the fix below) | stream: 8 completed tool calls, all executed by `x_*` tools (`x_keyword_search`, `x_semantic_search`; grok session history shows no other tool). Usage: input 20520, output 7076, reasoning 5913, cache read 22912, total 50508. |

## Bug found live and fixed

In the real stream, `tool_call.toolName` is the display label `X search:` (the fixtures had the real name there); the executed tool name is only in the completed `tool_call_update.rawOutput.name`. `parse_stream` took the union of both names, so the label counted as a completed non-`x_*` tool and every healthy run was rejected as `tools_unverified`. Fix: `rawOutput.name` is authoritative; `toolName` is used only when the update has no name. A completed call with no real name (label only) still fails closed. Unit-tested with two new `_unmeasured` fixtures.

The same run showed `wall_ms` and the token usage are captured on a rejected run (T3.2 accounting), as intended by this task.

## Acceptance status

- (a) ok fetch with at least one completed `x_*` call: NOT yet observed live. L2 had 8 `x_*` calls but was rejected by the bug above.
- (b) no completed non-`x_*` call: L2 stream contained none besides the label artefact (checked by name counts of rawOutput names in the session history), consistent with the denylist holding.
- Follow-up: one more live run of `uv run pytest -m integration tests/integration/test_x_live.py -s` with the fix, when budget allows. Expect about 70 s and about 50k tokens per fetch.

## L3: verification run by main after merge (2026-10-25)

- Command: `uv run pytest -m integration tests/integration/test_x_live.py -s`, giving **1 passed in 120.51s**.
- Outcome: `status ok`, reason none, completed calls `x_keyword_search` ×6 and `x_semantic_search` ×1, `foreign_tools` empty.
- Wall: 119,296 ms. Tokens: 43,213 total (input 14,845 · output 7,120 · reasoning 6,041 · cache read 21,248).
- Acceptance (a) and (b): **met live**. The rawOutput.name fix is confirmed on a healthy run.
