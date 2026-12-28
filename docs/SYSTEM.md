# The monitoring system: Watcher and Writer

The insight system now has a second half next to the predictors: a **monitoring system** that follows the
repository step by step, keeps a full picture of it, writes that picture down as a knowledge base and
checks what it writes. It runs **inside the sandbox**, like the predictors: it only ever receives the
time machine's events up to T, the code as of T, and diffs of commits the host has already released.
The oracle never enters the sandbox, so nothing it writes can know which bugs will come.

```
host (time machine)                         sandbox (python -I + jail, or docker --network none)
  Timeline: events <= T  ───────────────►   Watcher      one change record per released commit
  code snapshot at T     ───────────────►   Architecture modules, symbols, import graph, cycles (from the code at T)
  diff(sha) if released  ◄──────────────►   SystemicDetector  system-level findings (new / open / resolved)
                                            Writer       Markdown wiki + self-check (+ repair)
  mirror wiki  ◄──────────────────────────  TestWriter   a pytest file for a suspected bug (via the LLM gateway)
  run test in a locked-down container (verify.py): at the parent, at T, at the real fix
  score findings / tests against the oracle (watch.py, coverage.py)
```

Commands:
```
tm watch <owner/repo> --from 2021-01-01 --to 2025-01-01 --every-days 90      # wiki in data/<slug>/wiki, scores in watch.json
tm watch <owner/repo> ... --verify-top 2 --model claude-haiku-5-5             # + Writer tests run in Docker
tm coverage <owner/repo> --from ... --to ... --watch data/<slug>/watch.json  # caught / missed by type, reach, budget curve
```

`tm kbtests` scores saved patches by running the real fixes' tests in a container (`docs/KB_COMPARE.md`).
The wiki also reaches Claude: `tm kbcompare` puts the sections that match an issue in the prompt and compares the result with no
knowledge, index facts and a shuffled wiki. See `KB_COMPARE.md`.

## Requirements and where they are met

| Requirement | Where | How it is checked |
|---|---|---|
| Watcher & Writer architecture | `system/watcher.py`, `system/writer.py`, joined in `system/monitor.py`; started by `SandboxHost(system=...)` | `tests/test_system.py` |
| Builds its knowledge base step by step, without knowing the bugs | every step the Watcher sees only the events in (previous T, T]; the oracle is host-only | test: one change record per released commit, none after T |
| KB = full architecture and structure, not only bug fixes | `system/arch.py`: modules, public symbols, internal imports, components, tests that import each module, import-time cycles; component pages in the wiki | test on a package with relative / absolute / TYPE_CHECKING / JS imports |
| What each commit changed (state tracking) | Watcher change record: files by kind (code/test/doc/config/dep/CI), symbols added/removed/modified, public API changes, dependency changes; monthly change pages with one anchor per commit | diff-parser test |
| System-level problems, not only code-level | `system/systemic.py`: fix hotspots, hidden coupling, untested churn, import cycles, knowledge silos, API churn, god modules | scored against later bug fixes (lift, below) |
| Can it find every bug? Which ones does it miss? | `coverage.py`: recall per bug type, bugs no commit-level warning can reach, examples missed by every predictor | `tests/test_coverage.py` |
| Token saving while catching bugs | review-budget curve: recall when Claude reviews the top x% of the heuristic ranking, with its token cost; old history gets numstat-only records (`--detail-days`); the Writer re-renders only pages whose inputs changed | `tm coverage` output |
| Time machine | unchanged: incremental timeline, leak-proof sandbox | existing tests |
| Large and small repos | incremental Watcher / architecture / Writer; scale run on django below | timings in `watch.json` |
| The Writer checks its own output | every step: all links resolve, every cited commit/issue is visible at T, a sample of claimed imports is re-read from the code; pages at fault are re-rendered and checked again | test: a corrupted page is caught and repaired |
| ... and verifies a bug scenario with a test | `system/testwriter.py` writes a pytest file for a suspected bug; `verify.py` runs it in a container at the commit's parent, at T and at the real fix; a test that does not run goes back once with its error | `tests/test_verify.py` (seeded bug, needs Docker) |
| Runs in a sandbox | all of the above runs in the sandbox worker (`--sandbox docker` for the container runtime); tests run in a separate container with no network, read-only root, no capabilities, unprivileged user, memory/pid limits | leak probe, sandbox tests |

## Results

### Systemic findings vs later bug fixes
A finding open at T is a hit when a bug fix in (T, T+180 days] touches a file in its scope. "chance" is
what random files of the same scope size would get (share of the source files at T that got a fix);
lift = hit rate / chance.

python-on-whales (2021-01 to 2025-01, every 120 days, 13 steps):

| detector | finding-steps | hit rate | chance | lift | median lead |
|---|---|---|---|---|---|
| fix_hotspot | 3 | 0.67 | 0.13 | 5.2 | 151 d |
| god_module | 10 | 0.30 | 0.08 | 3.8 | 62 d |
| import_cycle | 25 | 0.60 | 0.24 | 2.5 | 62 d |
| knowledge_silo | 9 | 0.44 | 0.19 | 2.3 | 78 d |
| api_churn | 12 | 0.50 | 0.22 | 2.3 | 76 d |
| hidden_coupling | 1 | 1.00 | 0.11 | 9.0 | 100 d |
| **all findings** | | 38% of later-fixed files were in a finding's scope | 12.6% of files flagged | **3.0** | |

click (2021-01 to 2025-01, every 90 days, 17 steps): overall lift **3.1** (29% of later-fixed files in scope,
9.5% of files flagged); api_churn lift 3.2, god_module 5.3, fix_hotspot 2.2, import_cycle 2.0.

Sample sizes per detector are small (one to a few dozen finding-steps); read the lifts as direction, not as
precise values. Fix detection is keyword-based (see GROUND_TRUTH.md), so "bug fix" is approximate.

### Which bugs are caught, which are not (python-on-whales, every 30 days)
Commit-level warnings (Output 1) can only flag commits from the last 30 days at T. Of 499 bug-introducing
commits traced by SZZ from fixes in the windows, **24 (4.8%) were in reach**; 393 were older than the
lookback, 82 were introduced after T (and fixed inside the window), and 86 of 383 fixes could not be traced
to any commit (they only add lines). So a commit-level warning cannot, by construction, find most bugs.

The system level covers part of the rest: **98 of 159 fixes of out-of-reach bugs (62%) touched a file an
open systemic finding pointed at**, while the findings cover about 13% of the files.

Recall of reachable bugs by type (flagged in the top 20%):

| type | bugs | kb_heuristic | most_changed_files | random |
|---|---|---|---|---|
| logic (other) | 12 | 0.75 | 0.50 | 0.08 |
| docs/typo | 5 | 0.40 | 0.20 | 0.00 |
| crash/exception | 3 | 0.33 | 0.33 | 0.00 |
| build/packaging | 3 | 0.00 | 0.00 | 0.00 |
| performance | 1 | 0.00 | 1.00 | 0.00 |

Missed by every predictor: build/CI breakages (the heuristic only looks at code files), documentation build
failures, and bugs introduced by large feature commits that rank low because their files had no history yet.

Review budget (KB heuristic ranking; 350 tokens per reviewed commit, the dry-run estimate):

| reviewed | commits | ~tokens | recall |
|---|---|---|---|
| top 5% | 53 | 19k | 0.42 |
| top 10% | 72 | 25k | 0.46 |
| top 20% | 118 | 41k | 0.50 |
| top 50% | 258 | 90k | 0.75 |
| all | 498 | 174k | 1.00 |

Half of the reachable bugs are in the top 20%, at a quarter of the tokens of reviewing everything.

### Writer self-check
python-on-whales: 13 of 13 steps passed; click: 17 of 17. On its first run the check failed from step 3 on:
component pages that were not re-rendered still linked to findings that had been resolved, and old change
pages linked to issues that had dropped off a capped issues page. Both were fixed (pages follow the findings
in their scope; issues are paged by number), and the Writer now repairs pages at fault before it releases a
step.

### Large repo: django
django/django, git data only (52,585 commits on all branches, 2,943 Python files), 2023-01 to 2025-01 every
90 days (9 steps):

| detector | finding-steps | hit rate | chance | lift | median lead |
|---|---|---|---|---|---|
| god_module | 73 | 0.93 | 0.05 | 20.1 | 40 d |
| hidden_coupling | 78 | 0.59 | 0.09 | 6.6 | 61 d |
| api_churn | 43 | 0.44 | 0.08 | 5.7 | 33 d |
| fix_hotspot | 459 | 0.75 | 0.17 | 4.4 | 40 d |
| import_cycle | 60 | 0.85 | 0.21 | 4.0 | 39 d |
| knowledge_silo | 3 | 1.00 | 0.25 | 4.0 | 43 d |
| untested_churn | 6 | 0.00 | 0.05 | 0.0 | - |
| **all findings** | | 58% of later-fixed files were in a finding's scope | 6.5% of files flagged | **8.9** | |

`untested_churn` does not work on django (django's tests live in a top-level `tests/` tree that is often
changed in separate commits). It is the weakest detector: it rarely fires (once on click, never on python-on-whales) and missed on django.

### Scale
Same code, process sandbox, one laptop:

| repo | commits | steps | first step | later steps (avg) | change records / step | modules parsed / step | wiki pages (rewritten / step) | wall |
|---|---|---|---|---|---|---|---|---|
| pallets/click | 1.7k | 17 | 7 s | 1.7 s | 32 | 14 | 149 (12) | 35 s |
| python-on-whales | 0.8k | 13 | 8 s | 1.6 s | 36 | 35 | 115 (31) | 28 s |
| django | 52.6k | 9 | 141 s | 20 s | 366 | 280 | 2,448 (220) | 5 min |

The first step does the bulk once: on django it builds 46,172 change records, but only commits from the
year before the first T get a diff (`--detail-days 365`: 4,323 diffs, 23.8 MB); the other 44,776 get a
numstat-only record, and all 2,866 modules are parsed. After that a step costs what changed since the
previous one: about 370 commits, 280 re-parsed modules and 220 rewritten pages for 90 days of django. Time
in the sandbox on django: Watcher 153 s (mostly the host's `git show` per diff), architecture 28 s, Writer
66 s, detectors 0.1 s.

### Live Claude: how many bugs does it find? (2026-12-02)
python-on-whales, 2021-01 to 2025-01, every 30 days (47 steps), `tm coverage` with `--llm live` and a hard
dollar cap (`--max-cost`). Script and outputs: `runs/live/`. Total spent: **$1.66**.

| run | cost | bugs flagged (of 24 reachable) | Out1 precision | Out1 recall | Out1 F1 | median lead | Out2 F1 |
|---|---|---|---|---|---|---|---|
| random | - | 1 | 0.07 | 0.03 | 0.04 | | 0.44 |
| kb_heuristic | - | **12** | 0.51 | 0.54 | **0.49** | | **0.62** |
| Claude Sonnet 5.5 | $0.39 | 9 | 0.26 | 0.41 | 0.30 | 17 d | 0.61 |
| Sonnet 5.5 + notes from its own mistakes (`model_miss`, `model_false_alarm`) | $0.52 | 10 | 0.38 | 0.41 | 0.36 | 22 d | 0.59 |
| Claude Opus 5.5 | $0.75 | 11 | 0.38 | 0.51 | 0.40 | 28 d | 0.61 |

By type, every model misses the 3 build/CI bugs and the performance bug: the prefilter sends Claude only the
top half of the heuristic ranking and CI-only commits rank low. Opus is the only one that beats the heuristic
on a type (crash/exception: 2 of 3 vs 1 of 3). The notes made Sonnet's flags more precise (0.26 -> 0.38, 27
`model_miss` and 86 `model_false_alarm` notes written, 435 note uses) at +35% tokens, without finding more
bugs. With 24 bugs in total, a difference of one or two bugs is within noise. None of the Claude runs beats
the KB heuristic on Output 1; reviewing with Claude is still worth it for the explanation per flag and for
Output 8 (next change), where it was far ahead in earlier runs.

### Does the knowledge base help Claude?
Same setting, each model run with the KB and without it (`--no-kb`: Claude reviews a seeded random sample of
the same size and its prompt has no file or author history, only the commit message and the diff). Script:
`runs/live/run_kb_ablation.sh`; report: `runs/live/make_report.py` builds an HTML page from the run files.

| model | bugs found without KB | with KB | precision without -> with |
|---|---|---|---|
| Opus 5.5 | 7 | 11 | 0.18 -> 0.38 |
| Sonnet 5.5 | 6 | 9 | 0.11 -> 0.26 |
| Haiku 5.5 | 8 | 10 | 0.24 -> 0.32 |

Every model finds more bugs, and is right more often, with the KB. With Sonnet, notes from the system's own
earlier mistakes on top of the KB found 10. `--kb-parts select,facts,arch` switches the KB's uses on one at a
time (which commits Claude reviews, history in the prompt, architecture of the code at T in the prompt);
those runs have not been done yet. Total API spend for all live runs: about $2.5.

### Leakage and memorisation audit (2026-12-10)
Did the model see the future, or remember the answers? Four checks:

1. **What the prompts contained.** `runs/live/audit_leakage.py` replays every live run from the response
   cache (no API cost): 7 runs x 47 prompts. 322 of 329 prompts were answered from the cache, so they are
   byte-for-byte the prompts sent; the other 7 failed with a connection error in the live run and fell back
   to the heuristic, which the replay reproduces. Each prompt was checked against the full history by the
   new LeakGuard (hashes, subjects and issue titles that only exist after T): **0 prompts with future data**,
   and every run's metrics came out identical to the saved run.
2. **The scoring.** `runs/live/verify_catches.py` re-checks each bug Opus was credited with, with git
   directly: **11 of 11** were committed before T, flagged at T, and a fix after T changes lines they wrote.
   Two of the fixes ("Fixed a typo", "Fixed secrets and added tests") look like SZZ label noise.
3. **Memory, asked directly.** `runs/live/memorization_probe.py` asks Opus and Sonnet from memory whether
   each of the 24 buggy commits (and 24 controls) was later fixed: both said they did not remember in all
   48 cases, and named no real fix ($0.18).
4. **Memory, measured.** Sonnet with the project's name, owner and PR numbers masked in every prompt
   (`--anonymize`) found 8 of 24 bugs, against 9 with the name visible: within noise ($0.38).

Enforcement from now on: every LLM request passes the LeakGuard in the sandbox host (`leakguard.py`); a prompt
with anything from after T is refused (the predictor falls back to the heuristic) and counted as
`llm_blocked_leak`; `SandboxHost(prompt_log=...)` keeps a JSONL audit of every prompt with its T and check.

## Limits
- Architecture is parsed for Python (ast) and JS/TS (relative imports); other languages get change records,
  findings from history and the wiki, but no import graph.
- Detector thresholds are hand-set; lifts are measured on three repos so far.
- The verification image has Python and pytest only: projects with runtime dependencies need their own image
  (`--verify-image`). Writer tests need a live LLM; without credentials the step is skipped.
- `untested_churn` uses "no test file changed in the same commits", not real coverage.
