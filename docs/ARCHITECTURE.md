# Architecture

```
git repo + GitHub API --ingest (incremental)--> tm.db (every row timestamped)
                                                   |
                                   Timeline: rows -> time-ordered events, cursor T
                                                   |  advance(T): only events in (prev T, T]
          +----------------------------------------+-----------------------------+
          | HOST (time machine)                                                  |
          |   Oracle [full history] ----- scores ---- replay_incremental --> metrics, report
          |   LLM gateway [API key, cache, budget]     |  queries / answers        |
          |   git on the clone [diff only for released commits]                  |
          +--------------------------------------------|-------------------------+
                         JSON lines on stdin/stdout    |
          +--------------------------------------------v-------------------------+
          | SANDBOX process per predictor (python -I, audit-hook jail)           |
          |   store.db (events <= T)  ->  incremental KnowledgeBase  ->  Predictor|
          |   code/ (git history up to T, optional)                              |
          +----------------------------------------------------------------------+
```
Data lives in `data/<owner>__<repo>/{repo,tm.db,llm_cache.jsonl,demo_report.html}` (gitignored).

## Modules (`timemachine/`)
- `store.py`: schema. Every table has `ts` = when the fact became visible. Tables: `commits`, `commit_files` (flags `is_test`, `is_doc`), `issues` (issues and PRs, `is_pr`), `issue_events`, `comments` (`kind` issue|review), `meta` (GitHub sync time).
- `ingest_git.py`, `ingest_github.py`: fill the store. GitHub via `gh` or REST + `GITHUB_TOKEN`; incremental after the first sync.
- `kb/events.py`: the single rule for *when a row becomes visible* (commits at committer time, issue events/comments at max(own time, issue creation)). Shared by the timeline and by `KnowledgeBase(view)`.
- `timeline.py`: host-side event list + cursor; time only moves forward.
- `kb/`: incremental KnowledgeBase (file history, commit/issue links, fix memory incl. late labels, incremental BM25).
- `sandbox/host.py`: starts and feeds a sandbox, serves its `diff`/`file_at` (refuses unreleased commits) and LLM requests, runs the leak probe.
- `sandbox/worker.py`: runs inside the sandbox; `SandboxView` has the same read API as `TimeView`.
- `sandbox/jail.py`: audit hooks (no files outside the sandbox dir, no network, no subprocesses, no ctypes).
- `predictor.py`, `heuristics.py`: interface + predictors without an LLM: random, size-only, most-changed-files, `kb_heuristic`,
  `kb_change` and `kb_bugs` (weights learned on past bugs, `docs/BUG_FINDING.md`), `kb_history` (Output 8, `docs/NEXT_CHANGE.md`).
- `metrics.py` (host): pooled scores, and the same-size ranking that takes commit size out of Output 1.
- `insight.py`: `ClaudeInsight`, the token-optimized Claude predictor (runs in the sandbox, no network).
- `llm.py`: host-side gateway to the Claude API (prompt caching, structured output, response cache, budget, usage/cost).
- `leakguard.py` (host): checks every prompt against the full history and refuses it when it holds anything from after T.
- `audit.py` (host): the trail of every request and prompt of a sandbox, scanned for leaks when it closes.
- `groundtruth.py`: `Oracle`, full-history labeler. Host only; never copied into a sandbox.
- `evaluate.py`: `replay` (rebuild, in-process) and `replay_incremental` (sandboxed, default).
- `snapshot.py`: `export_snapshot` (one-off) and `IncrementalSnapshot` (code at T inside a sandbox).
- `system/` (sandbox side, see `docs/SYSTEM.md`): `watcher.py` (change record per commit), `arch.py` (modules, imports,
  cycles from the code at T), `systemic.py` (system-level findings), `writer.py` (Markdown wiki + self-check and repair),
  `testwriter.py` (a pytest file for a suspected bug), `lessons.py` (what each past bug fix taught, written by an LLM; off by
  default), `wikisearch.py` (finds the wiki sections and lessons for a task), `monitor.py` (runs them once per step). On with
  `SandboxHost(system=...)`.
- `watch.py` (host): replays the monitor, mirrors its wiki, scores findings against later fixes. `verify.py` (host): runs
  the Writer's tests in a locked-down container. `coverage.py` (host): caught / missed bugs by type, reach, budget curve.
- `nextchange.py` (host): Output 8, tasks mined from history and the score of the predicted files and patch.
- `kbcompare.py` (host): the same issues with and without the knowledge base, plus controls (`docs/KB_COMPARE.md`).
  `kb/facts.py` and `kb/suggest.py` (sandbox) give the index facts and the KB's candidate files; `kb/precedents.py` (KB v2) the code
  of similar past changes, `kb/lookup.py` the code Claude asks for. `fullcontext.py` (sandbox): the arms without token savings, whole files and a
  conversation with any number of requests.
- `fixtests.py` (host): judges a patch by running the real fix's tests in a locked-down container.
- `learnbugs.py`, `bugbench.py`, `funcrisk.py` (host): fit and test the learned bug finders. `rescore.py`, `compare.py`: rescore
  and compare saved runs.
- `report.py`, `cli.py`: `tm ingest | replay | demo | snapshot | nextchange | watch | coverage | kbcompare | kbtests`.

## Deep knowledge base and learned scorer (sandbox side)
```
released commits <= T ──► FuncDiffs (kb/evidence.py)   what each commit changed, function by function (host: python diff driver)
released fixes  <= T ──► BugKB (kb/bugs.py)            one record per fix: where (functions), what (buggy / fixed lines),
                          host SZZ (basic | meta)        who (bug-introducing commits), issue, bug type; similar-bug search (BM25)
                         Evidence (kb/evidence.py)      per-commit facts: function history, known and similar past bugs, bugs
                                                         already traced, left-out partner files, PR / review / issue text
                         Claude (insight.py)            packets with that evidence; structured answers (defect, kind, areas,
                                                         incomplete, resembles) with --structured
                         LearnedRisk (kb/learn.py)      logistic regression refitted every step on commits whose outcome window
                                                         closed before T: KB facts (kb_learned) or KB facts + Claude's answers
                                                         (claude_insight --scorer learned); --deep turns all of it on
```
- **Labels inside the sandbox** are the oracle's rule seen at T: a commit first reviewed at t is positive when a fix
  released in (t, t + window] traces back to it. Only rows with t + window <= T are used, and SZZ is answered by the
  host for released fixes only, with the same rule as the oracle (`--szz basic|meta`).
- **Fair comparison**: `kb_learned` is the same model without Claude. What claude_insight --scorer learned adds over
  kb_learned is what Claude adds over the knowledge base; `largest_change` and `kb_heuristic` stay as the simple baselines.
- **Tests**: tests/test_bugs.py (records, similar-bug search, only released fixes; the learned ranking and the full
  Claude prompt are identical when the store holds no row after T), tests/test_szz_meta.py, tests/test_evidence.py.

## Leakage guarantee (spec: "enforced in code")
1. **Data**: a sandbox store only ever receives events with visibility time <= T (the worker also rejects any later event). Tested: sandbox store == TimeView(T) at every T.
2. **Code**: only predictor-side modules exist in the sandbox; the oracle, evaluator, TimeView and ingest code are not there.
3. **Git**: the sandbox cannot run git; the host serves diffs only for released commits. The optional code snapshot holds no objects after T.
4. **Process**: `python -I` (no env, no user site), env stripped of tokens/keys, cwd = sandbox dir, audit-hook jail, read-only SQL (SELECT only).
5. **LLM**: the API key stays on the host; the sandbox asks the gateway, and `leakguard.py` refuses a prompt that names a commit or quotes an issue or commit title from after T.
A shell-capable agent should run the same worker in a container (no network, only the sandbox mounted). Adding a data source = add it to `kb/events.py` and `TimeView._copy` with the same visibility rule, plus a test.

## Replay semantics
- Checkpoints: replay points T (Outputs 1/2) and, for each new issue with a known duplicate in (T, T+lookback], the second before it was opened (Output 3). One forward pass in time order.
- Outputs 1/2: candidates = commits in [T - lookback, T]. Each predictor scores them; the top `top_frac` are flagged and compared to the oracle's positives from (T, T+window].
- Output 3: hit if any top-k result is in the issue's later-declared duplicate targets. "duplicate of #N" is removed from the query text.
