# Current state (as of 2026-12-28)

## Headline
1. **Next code change (Output 8) is the main result.** Claude Haiku 0.74 vs 0.46 first guess right on 61 issues. History of
   similar past work (`kb_history`) lifts the no-LLM baseline on pull-request tasks, not on issues (`docs/NEXT_CHANGE.md`).
2. **Risky commits (Output 1):** `kb_bugs`, learned from bugs whose culprit the developers named, catches 449 of 879 over five
   projects (each held out), against 349 for the heuristic and 393 for size. Worse than both on python-on-whales, where labels
   come from blame (`docs/BUG_FINDING.md`). Counts of past changes and fixes add little.
3. **Which commit caused this bug?** The knowledge base puts the right commit in the top 5 for 56% of 115 real bug reports, against
   30% and 43% for two git searches; each project was held out (`docs/CULPRIT.md`). The first use where the knowledge base clearly helps.
   With Claude Haiku on top it reaches 62%, but a Haiku that searches git itself reaches 59%.
4. **Token savings, measured:** our packets read commits 6.3x cheaper than one full diff per request, without a measurable loss (`docs/BUG_FINDING.md`).

## Done
- Timestamped SQLite store (commits, per-file changes, issues/PRs, issue events, comments).
- Ingestion: git (`git log --numstat`) and GitHub (issues, repo-wide issue events, issue + review comments) via `gh` or, without `gh`, the REST API with `GITHUB_TOKEN`. **Incremental**: re-running `tm ingest` fetches the clone and only GitHub data updated since the last sync (`meta` table keeps the sync time).
- `TimeView`: leak-proof snapshot at T (rebuild mode).
- **Incremental time machine** (`timeline.py`, `kb/events.py`): the store becomes one time-ordered event list; each step releases only the events in (previous T, T]. The KB (`kb/base.py`) updates from new events instead of being rebuilt, including late facts (a `bug` label that arrives after the commit that closed the issue turns that commit into a fix).
- **Sandbox** (`sandbox/`): each predictor runs in its own `python -I` process with only the predictor-side modules copied in (no oracle, evaluator, TimeView or ingest code), its own store fed with events <= T, an audit-hook jail (no files outside its dir, no network, no subprocesses, no ctypes), a strictly read-only SQL connection, and host-checked `diff()`/LLM requests. Optional: a git repo with the code as of T, updated incrementally (`snapshot.IncrementalSnapshot`). A leak probe tries 7 ways to read the future; all are blocked.
- `Oracle`: ground truth for Outputs 1 (SZZ), 2, 3.
- Evaluation: rebuild loop (`replay`) and incremental sandboxed loop (`replay_incremental`, the default). Tests show both give identical metrics. Precision/recall/F1, lead time, hit@k. Replay points with no positives are skipped (not scored 0).
- **Claude predictor** (`insight.py`, `ClaudeInsight`), token-optimized: heuristic prefilter, one batched request per step for Outputs 1+2, compact packets (short ids, numbers from the KB, diffs cut to changed code lines), cached system prompts, BM25-gated issue reranking, host-side response cache and token budget (`llm.py`). With no API key it runs as a dry run and equals `kb_heuristic`.
- Output 3 queries have "duplicate of #N" removed (the stored body is the latest edit and the oracle reads its answer from that text). `--keep-dup-markers` restores the old behaviour.
- `tm demo`: live timeline + HTML report (results, token use, sandbox, leak probe, per-step flags).
- **Output 8, next code change** (`nextchange.py`, extension beyond PROJECT.pdf; see `docs/NEXT_CHANGE.md`): tasks mined from history (an issue a commit closed, or the PR it came from); at T = just before the commit each sandbox gets only the task number and the code as of T, predicts the files to change and (Claude) the patch; scored by hit@1/hit@3/recall@5/MRR and changed-line F1 against the real commit. `tm nextchange`.
- **Insight memory, step 1** (`kb/memory.py`): per-repo, append-only, dated notes the system writes for later steps. Notes are versions (id, created_at, kind, scope, claim, evidence, confidence, status); reads are filtered by `created_at <= T`; evidence must be visible in the KB at the note's date; the host stores them in a JSONL notebook (`SandboxHost(memory_path=...)`) and a warm start is refused if the notebook holds a note newer than the run's first T. Deterministic `file_hotspot` notes are derived every step. **Step 2**: with `ClaudeInsight(memory=True)` (CLI: `--memory NOTEBOOK`, claude_insight only) the notes relevant to the files/text at hand (`retrieve(as_of=T)`) go into the user turn of the commit-review, issue-rerank and file-localization prompts, with a short fixed addendum in the system prompt; off by default so existing prompts and caches are unchanged. Placebo controls: `--memory-mode generic` (same notes retrieved, facts removed) and `shuffled` (another file's facts); `python -m timemachine.compare off.json on.json placebo.json` prints metrics and per-step flips. **Results so far (Haiku 5.5, memory on vs off)**: Out1 F1 click 0.458→0.500, mopidy-spotify 0.526→0.587; Out2 unchanged (0.441→0.441, 0.560→0.557); each Out1 gain is one commit, so not yet distinguishable from noise. **Placebo on mopidy-spotify: generic and shuffled notes also reach 0.587**, so that gain does not come from what the notes say (`runs/memory_notes/`). **Not yet**: LLM `reflect` step, confirm/refute logic.
- **Monitoring system (Watcher + Writer)** (`system/`, `tm watch`; see `docs/SYSTEM.md`): runs in the sandbox next to the predictors. The Watcher turns every released commit into a change record (files by kind, symbols added/removed/modified, public API and dependency changes); the architecture model keeps modules, imports, components and import cycles from the code at T, re-parsing only changed files; seven systemic detectors (fix hotspot, hidden coupling, untested churn, import cycle, knowledge silo, API churn, god module) open and resolve findings over time; the Writer keeps a cross-referenced Markdown wiki and checks it every step (links, citations visible at T, import claims re-read from the code), repairing pages at fault. Findings vs later bug fixes: overall lift 3.0 (python-on-whales), 3.1 (click), 8.9 (django, 52.6k commits; 9 steps in 5 min).
- **Bug coverage** (`coverage.py`, `tm coverage`): recall per bug type, bugs out of reach of commit-level warnings (python-on-whales: only 4.8% of bug-introducing commits are inside the 30-day lookback; 62% of fixes of the older bugs touched a file a systemic finding pointed at), and recall per review budget with its token cost.
- **Writer test verification** (`system/testwriter.py`, `verify.py`, `tm watch --verify-top N`): the Writer writes a pytest file for a suspected bug; the host runs it in a container with no network at the commit's parent, at T and at the real fix; a test that does not run is sent back once with its error.
- **Does the knowledge base help Claude fix issues?** (`kbcompare.py`, `tm kbcompare`; see `docs/KB_COMPARE.md`): the same issues and model with no KB, index facts, the Writer's wiki, lessons, or KB-suggested files, plus placebo and control arms; paired differences with 95% intervals; a dry run prices a live run first. **Result (Haiku 5.5): no benefit shown.** Judged by the real tests on 50 issues, Claude alone solved 13, with lessons 13, with unrelated lessons 12.
- **Lessons** (`system/lessons.py`, off by default): the Writer's LLM agent reads each past bug fix once and writes the root cause, the broken rule and when to remember it; lessons naming code that cannot be found are rejected.
- **Scoring by the real fix's tests** (`fixtests.py`, `tm kbtests`, `tm kbcompare --run-tests`): runs them on Claude's patch in a locked-down container. 51 of 110 issues have tests that can judge; the real fixes pass in 51 of 51.
- **Patch retry** (`tm kbcompare --retry`, off by default): one more request when an edit does not apply. 18 of 39 retries gave a usable patch, no further issue was solved.
- Tests: 150, two of which need Docker (kbcompare, lessons, test scoring; monitoring system: diff parser, architecture incl. cycles and incremental re-parse, detectors open/resolve, wiki never cites the future, self-check catches and repairs; coverage adds up; Writer test on a seeded bug in Docker. Earlier: notes: versioning, time filter, evidence guard, resume == continuous run, future notebook refused; incremental KB == rebuilt KB; sandbox store == TimeView at every T; incremental replay == rebuild replay for all baselines; leak probe; snapshot has no future objects; LLM gateway caching/budget/request shape with a fake client; GitHub ingest full + incremental with canned pages).

## Not done
- **A knowledge base that improves fixes.** Live on 110 issues (2026-12-28): letting Claude ask once for missing code solves 18 of 51 judged issues instead of 13. KB v2 (real code of similar past changes) also solves 18, so it adds nothing measurable on top of asking. On click (2026-12-30), whole files and unlimited requests solve 11 of 34 (alone 5, asking once 9), and the same with the whole KB 10 (`docs/KB_COMPARE.md`). In 29 of the 37 judged issues it did not solve alone, it saw only part of a right file.
- **Issue fixing with a stronger model.** All issue-fixing runs used Claude Haiku 5.5. Opus 5.5 and Sonnet 5.5 were used for risky commits only (`docs/SYSTEM.md`). The 395-PR next-change run has not been run live.
- **click GitHub data on this machine**: needs `gh auth login` or `GITHUB_TOKEN` (anonymous REST is 60 requests/hour). Until then Output 3 is n/a in `tm demo`.
- Container runtime for the sandbox exists (`--sandbox docker`: no network, read-only root, no capabilities, unprivileged user), but has not been run on this machine yet: Docker Desktop's engine fails to start here (stale socket files in `%LOCALAPPDATA%/Docker/run`). The same blocks the Writer-test run on a real repo; the seeded-bug test (`tests/test_verify.py`) is skipped without Docker.
- Output 4 (similar bug from diffs), 5, 7, 6 / Input 5 (CI data).
- PR-to-commit mapping; repo selection incl. periods after the model's training cutoff; random baseline over several seeds; confidence intervals.

## Known gaps / caveats
- **Edited text leaks**: GitHub returns only the latest issue/PR title and body (and comment text). Dup markers are redacted for Output 3; other edits are still visible.
- The audit-hook jail stops Python-level access, not native code. Our predictors are fine; untrusted agents need the container.
- Visibility time of a commit = committer date; rebases/force-pushes can distort (also for the code snapshot, which picks the last first-parent commit with committer date <= T).
- Output 3 truth can point at an issue newer than the query; `marked_as_duplicate` events are unused.
- Output 1 positives are few (keyword fix detection); Output 2 truth is heuristic.

## Live Claude results (Claude Haiku 5.5, effort low, 2026-11-11)
`tm demo ... --llm live --model claude-haiku-5-5` and `tm nextchange ... --kinds issue` (same settings as the tables below). All three runs together cost about $0.10.

| F1 | kb_heuristic | claude_insight (Haiku) | real usage | cost |
|---|---|---|---|---|
| python-on-whales Out1 risky change (24 positives, 15 points) | **0.493** | 0.329 | 118k input, 54k cache read, 16k output | $0.02 |
| python-on-whales Out2 missing tests (146 positives, 40 points) | **0.624** | 0.612 | (same run) | |
| click Out1 risky change (10 positives, 6 points) | 0.444 | **0.458** | 44k input, 24k cache read, 7k output | $0.01 |
| click Out2 missing tests (72 positives, 15 points) | **0.481** | 0.441 | (same run) | |

On Outputs 1-2 Haiku does not beat the KB heuristic (much worse on python-on-whales risky change). In `ClaudeInsight` the LLM score alone orders the reviewed commits; blending it with the heuristic score, or a stronger model on a sample, are the next things to try.
On Output 8 (next code change, 61 issues) Haiku is far better than the heuristic: first guess right 74% vs 46%, patch changed-line F1 0.385 (see `docs/NEXT_CHANGE.md`).
Real input tokens were about 2x the 4-chars-per-token estimates (code tokenizes densely); output was below the estimate.

## Results (pallets/click, git data only, T every 60 days 2021-01 to 2025-06, window 180d, lookback 30d, top 20%)
From `tm demo pallets/click --from 2021-01-01 --to 2025-06-01 --llm dry-run` (incremental, sandboxed):
| | random | most-changed-files | kb_heuristic | claude_insight (dry run) |
|---|---|---|---|---|
| Out1 F1 (10 positives, 6 points) | 0.083 | 0.333 | 0.444 | 0.444 |
| Out2 F1 (72 positives, 15 points) | 0.344 | 0.464 | 0.481 | 0.481 |
| Out3 hit@5 | needs GitHub data | | | |

Random differs from the 2026-11-04 table because its random stream is no longer shared with Output 3. Dry-run claude_insight is by design identical to kb_heuristic.
Incremental run: 27 checkpoints, each sandbox received 1,731 events once vs 40,271 rows a per-checkpoint rebuild copies (23x); ~90 s for 4 predictors.
Token design (estimates, 4 chars/token): 257 candidates -> 154 sent, 23 requests instead of 257, diffs 1.7 MB -> 65 KB, prompts ~36k tokens vs ~398k naive (-91%).
