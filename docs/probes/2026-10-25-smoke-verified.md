# Live smoke 2026-10-25 verified (T1.13)

## Pytest result (raw)

Command: `uv run pytest -m integration tests/integration/test_live_smoke.py -v -p no:cacheprovider`

```
tests/integration/test_live_smoke.py::test_one_live_analysis_on_the_three_subscriptions PASSED [100%]
======================== 1 passed in 322.92s (0:05:22) =========================
```

- Exit code: 0 (green, not skipped). One live run only; no rerun needed.
- Doctor (live=False) after the run: ok=true, warnings=none; chatgpt, claude and grok logged in.
- Fallbacks: none (no fallback_from for any role). The thesis line is omitted on purpose (MISTAKES #11, #19).

## Run detail (written by the test)

- Ticker/date: NVDA 2026-10-23; analysts market,sentiment,news,fundamentals; debate rounds 1, risk rounds 1
- Entry: real CLI (`--ticker --date --save --no-show --analysts`), `TRADINGAGENTS_FORK=1`, default role map
- Total wall time: 318 s (5.3 min)
- CLI return code: 0
- Logins before the run: chatgpt=ok, claude=ok, grok=ok
- Final rating: Underweight
- Errors (category only): none

## Per role

| role | provider | model | calls | failures | in tokens | out tokens | wall ms | fallback_from |
|---|---|---|---|---|---|---|---|---|
| aggressive_debator | chatgpt | gpt-6-luna | 1 | 0 | 8493 | 822 | 17930 | - |
| bear_researcher | chatgpt | gpt-6-luna | 1 | 0 | 10849 | 1462 | 30912 | - |
| bull_researcher | chatgpt | gpt-6-luna | 1 | 0 | 8022 | 1487 | 31446 | - |
| conservative_debator | chatgpt | gpt-6-luna | 1 | 0 | 10095 | 683 | 15377 | - |
| fundamentals_analyst | chatgpt | gpt-6-luna | 2 | 0 | 6550 | 2121 | 46605 | - |
| market_analyst | chatgpt | gpt-6-luna | 4 | 0 | 23673 | 1615 | 41194 | - |
| neutral_debator | chatgpt | gpt-6-luna | 1 | 0 | 11122 | 658 | 14659 | - |
| news_analyst | chatgpt | gpt-6-luna | 2 | 0 | 4860 | 1510 | 34854 | - |
| portfolio_manager | claude_code | opus | 1 | 0 | 6992 | 2385 | 23355 | - |
| research_manager | chatgpt | gpt-6.1-sol | 1 | 0 | 3637 | 548 | 19430 | - |
| sentiment_analyst | grok_build | grok-4.7 | 1 | 0 | 19002 | 10329 | 148908 | - |
| trader | chatgpt | gpt-6.1-sol | 1 | 0 | 2514 | 355 | 11019 | - |

## Per provider

| provider | calls | failures | in tokens | out tokens |
|---|---|---|---|---|
| chatgpt | 15 | 0 | 89815 | 11261 |
| claude_code | 1 | 0 | 6992 | 2385 |
| grok_build | 1 | 0 | 19002 | 10329 |

- Claude (opus) tokens: 9377 (in 6992, out 2385)
- Grok tokens: 29331 (in 19002, out 10329)
- Total calls: 17 (failures 0)
