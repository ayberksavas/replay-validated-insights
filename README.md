# Time Machine: replay-validated insights for software quality

Two systems, one repo:

1. **Insight system (first version)**: an incrementally updated knowledge base over a repo's history (commits, issues, PRs, tests/docs) plus a token-optimized Claude predictor that flags risky changes, missing tests and similar past issues.
2. **Time machine (built)**: replays a repo's history *incrementally*. Each system under test runs in its own sandbox process that is fed only the data up to T, step by step, and produces insights. We then check them against what actually happened after T (within a window, e.g. 6 months) and score precision / recall / F1 / lead time.

**Where it works today:** predicting the next code change. Given an issue, Claude Haiku's first guess at the file is right 74% of the time, against 46% for text search (python-on-whales, 61 issues; `docs/NEXT_CHANGE.md`). For bugs, `kb_bugs` (learned from other projects' past bugs, no LLM) catches 449 of 879 in the riskiest 20% of commits, against 349 for the hand-set heuristic and 393 for plain commit size, over five projects each scored by a model that never saw it. On one small project outside that set it does worse than both (`docs/BUG_FINDING.md`).

**Where the knowledge base helps most:** finding the commit that caused a reported bug. The right one is in the top 5 for 54% of 138 real reports, against 42% for the best plain git search we tried (`docs/CULPRIT.md`).

Spec of inputs, outputs and ground-truth rules: `PROJECT.pdf`. Original notes: `initial_info.md`.

## Docs (read in this order)
- `docs/STATE.md`: what is done, what is not, known gaps, results so far. **Start here.**
- `docs/ARCHITECTURE.md`: modules, data model, the leakage guarantee.
- `docs/GROUND_TRUTH.md`: how each output is labeled by the oracle, and its weaknesses.
- `docs/HOWTO.md`: setup, ingest, replay, writing your own `Predictor`.
- `docs/ROADMAP.md`: prioritized next steps.
- `docs/INSIGHT_PLAN.md`: design and task list for the insight system.
- `docs/DEMO.md`: demo script.
- `docs/FINDINGS_AND_DEMO.md`: findings, cost, and the demo step by step. `docs/FUTURE_PLAN.md`: what to try next. (Turkish: `docs/BULGULAR_VE_DEMO.md`, `docs/GELECEK_PLANI.md`.)
- `docs/CULPRIT.md`: finding the commit that caused a reported bug, the use where the knowledge base clearly helps.
- `docs/BUG_FINDING.md`: the learned bug predictor `kb_bugs`, its benchmark and results.
- `docs/FUNCTION_RISK.md`: why ranking commits measures size, and the function-level bug test.
- `docs/NEXT_CHANGE.md`: Output 8, predicting the next code change (files + patch) for an issue or PR.
- `docs/KB_COMPARE.md`: does the knowledge base help Claude fix issues? Method, test-based scoring and all results.
- `docs/SYSTEM.md`: the monitoring system (Watcher, architecture, systemic findings, Writer wiki and its checks), bug coverage, scale.

## Quick start
```
pip install -e ".[llm,dev]"
tm ingest pallets/click                       # clone + git + GitHub data (gh login or GITHUB_TOKEN); incremental on re-runs
tm demo pallets/click --from 2021-01-01 --to 2025-06-01   # sandboxed incremental replay, live timeline + HTML report
tm replay pallets/click --from 2021-01-01 --to 2025-06-01 --every-days 60
tm nextchange gabrieldemarmiesse/python-on-whales --from 2020-08-01 --to 2026-11-01 --kinds issue   # Output 8
tm watch pallets/click --from 2021-01-01 --to 2025-01-01      # Watcher + Writer in the sandbox: wiki + scored findings
tm coverage pallets/click --from 2021-01-01 --to 2025-01-01 --watch data/pallets__click/watch.json
python -m pytest tests
```
