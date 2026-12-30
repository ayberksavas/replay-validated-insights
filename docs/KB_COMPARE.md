# Does the knowledge base help the LLM? (`tm kbcompare`)

The project's main question: does Claude solve issues better WITH the knowledge base than without it? The same
model gets the same issues; only the knowledge in the prompt, or the candidate files the KB adds, differs.

```
tm kbcompare gabrieldemarmiesse/python-on-whales --from 2020-08-01 --to 2026-12-01 --llm dry-run   # free: prompts, sizes, leak audit
tm kbcompare gabrieldemarmiesse/python-on-whales --from 2020-08-01 --to 2026-12-01 --llm live      # Haiku 5.5, stops at --max-cost (default $1)
```

| arm | knowledge in the prompt |
|---|---|
| `none` | nothing: the task and the code only |
| `index` | facts from the index (`kb/facts.py`): commits, fixes and authors per candidate file, similar past issues and the files changed for them |
| `wiki` | the sections of the Writer's wiki that match the task (`system/wikisearch.py`) |
| `shuffled` | placebo: unrelated wiki sections of the same kinds and about the same length |
| `files` | no text; 4 more candidate files suggested by the KB (`kb/suggest.py`): changed for earlier commits and issues with similar words |
| `wiki+files` | the same 4 files, and the wiki sections |
| `lessons` | lessons Claude wrote from each past bug fix (`system/lessons.py`), the ones that match the task |
| `lessons-shuffled` | placebo: lessons of unrelated fixes |
| `more` | control: 4 more candidate files from the code search itself, no KB |
| `ask` | no KB, but Claude may ask once for code it was not shown |
| `kb2` | KB v2: the real code of similar past changes, and who uses the code; may ask as well, and then also gets past changes to what it asked for |
| `kb2-shuffled` | placebo: unrelated past changes in the same form and about as long; may ask as well |
| `full` | no savings, no KB: whole source files, and Claude may ask for any file, definition or search as often as it wants |
| `max` | the same as `full`, plus everything the KB has, and it may also ask for history, commits, issues and wiki pages |

## How it works
- A task is an issue that a real commit closed (`docs/NEXT_CHANGE.md`), replayed one second before that commit.
  Claude first picks the files to change, then writes the patch. The knowledge block goes in both requests.
- One sandbox runs the Watcher and the Writer up to T, then answers the task once per arm. The first 8 candidate files
  come from a search of the code alone. The KB's 4 extra files are listed after them, unmarked. The run stops if the lists differ.
- Wiki search: pages are cut into sections (one commit, issue, finding or component part) and ranked with BM25. Sections
  naming a candidate file count 1.5x, each kind has a cap, and a request gets at most `--knowledge-chars` (6,000).
- A task counts only if Claude answered in every arm. A task without a patch scores 0.

## Reading the result
The main metric is `patch_f1`: overlap of the patch's changed lines with the real commit. Every pair of arms gets the mean
per-task difference with a 95% bootstrap interval. "The wiki helps" is printed only when the wiki beats `none` AND
`shuffled`: beating `none` alone could just be the effect of a longer prompt.

## Keeping the answer out
- Commits, issues and pull requests that name the task's own issue are hidden from the KB in every arm.
- Tasks whose change was already committed under the same subject before T (backports) are skipped.
- The leak audit scans every prompt for commits, issues and dates after T.

## Dry-run check (2026-12-25, no API calls)
| repo | tasks | a right file is among the 8 candidates | wiki text names a right file | placebo names one |
|---|---|---|---|---|
| python-on-whales | 61 | 85% | 55 | 8 |
| click | 38 | 97% | 38 | 13 |
| jwst (latest 25 since 2024) | 25 | 80% | not measured | not measured |

0 leaks found in all three. This shows that the wiki search finds relevant text, not that it helps Claude.

## Live result: python-on-whales, 61 issues, Haiku 5.5 (2026-12-25)
All 61 answered in every arm, 488 calls, $0.35, 0 leaks. Files: `runs/kbcompare/pow_haiku.json`, `.log`.

| | none | index | wiki | shuffled |
|---|---|---|---|---|
| hit@1 | 0.754 | 0.770 | 0.754 | 0.754 |
| patch_f1 | 0.314 | 0.292 | 0.283 | 0.303 |
| wrote a patch | 0.820 | 0.820 | 0.770 | 0.820 |

patch_f1, wiki minus none: -0.032 [-0.078, +0.009]; wiki minus shuffled: -0.020 [-0.067, +0.019]. **No benefit shown** from
the current wiki or from the index facts. With this spread, a true gain of about 0.06 or more would probably have been seen.

## Letting the KB add candidate files (2026-12-27)
How the files are chosen was decided on 200 jwst issues, never on python-on-whales. Share of issues with a right file offered:

| 8 files | +4 code search | +4 past commits and issues (used) | +4 past commits only | +4 co-change | +4 imports | +4 all KB sources |
|---|---|---|---|---|---|---|
| 81.5% | 86% | 89.5% | 90% | 86% | 84% | 87% |

Live, the same 61 python-on-whales issues (`runs/kbcompare/pow_haiku_files.json`): $0.18 for 305 new calls, 0 leaks.

| | none | wiki | more | files | wiki+files |
|---|---|---|---|---|---|
| right file offered | 85% | 85% | 88% | 90% | 90% |
| hit@1 | 0.754 | 0.754 | 0.803 | 0.770 | 0.787 |
| patch_f1 | 0.314 | 0.283 | 0.360 | 0.321 | 0.329 |
| wrote a patch | 0.820 | 0.770 | 0.902 | 0.869 | 0.836 |

patch_f1: files minus none +0.006 [-0.031, +0.056]; files minus more -0.040 [-0.083, -0.008]; more minus none +0.046
[+0.002, +0.103]. **The KB's files show no benefit, and plain code search did better.** The gain of `more` rests mostly on three
issues (#472, #555, #259), and with 12 pairs compared an interval that barely excludes 0 is weak evidence.
The four older arms reuse their saved answers; 5 issues in `shuffled` were partly asked again, because the wiki listed tied
dependencies in random order (now sorted by name).

## The Writer as an LLM agent: lessons (2026-12-27)
```
tm kbcompare gabrieldemarmiesse/python-on-whales --from 2020-08-01 --to 2026-12-01 --arms none,lessons,lessons-shuffled --llm dry-run
```
At each step the agent reads every bug fix that became visible (issue, comments written before the fix, commit message, diff)
and writes the root cause, the rule that was broken, how the project fixed it, and when to remember it. One request per fix.
- A lesson naming code that is neither in its material nor in the fixed files is rejected; Claude may also answer that a fix teaches nothing.
- Lessons about the task's own issue are hidden, as in the other arms. They are pages of the wiki (`lessons/<month>.md`) with
  a search index of their own, so the `wiki` arm's prompts do not change.
- If a fix got no answer (cost cap, API error), the lesson arms of that task do not count.
- A dry run uses stand-in lessons, so it says nothing about how good the lessons are.

Estimated cost with Haiku 5.5 before the first live call, for `none` (free where saved), `lessons` and `lessons-shuffled`:

| repo | issues | fixes to read | writing lessons | answering | total |
|---|---|---|---|---|---|
| python-on-whales | 61 | 116 | $0.04 | $0.20 | $0.24 |
| click (since 2014) | 49 | 324 | $0.12 | $0.20 | $0.32 |
| jwst (latest 100 since 2024) | 100 | 1,961 | $0.80 | $0.45 | $1.25 |

0 leaks in all three. The estimate uses token counts measured in the earlier live runs; how long the agent's answers will be is
an assumption (the same as the other requests).

### Live result: python-on-whales and click, 110 issues, Haiku 5.5
$0.50 in all (with $0.02 for a first batch read by hand), 0 errors, 0 leaks. 109 issues count: on click #2522 one arm gave no
usable answer. The agent read 440 fixes and kept 321 lessons (94 taught nothing, 25 named code that could not be found).
Files: `runs/kbcompare/pow_lessons.*`, `click_lessons.*`, `early_lessons.md`. The main score (patch_f1, both repos pooled) was fixed before the run.

| pooled, 109 issues | none | lessons | lessons-shuffled |
|---|---|---|---|
| hit@1 | 0.780 | 0.789 | 0.771 |
| patch_f1 | 0.252 | 0.224 | 0.238 |
| wrote a patch | 0.853 | 0.835 | 0.835 |

patch_f1: lessons minus none -0.028 [-0.062, +0.004] (15 better, 25 worse, 69 same); lessons minus shuffled -0.014 [-0.035,
+0.008]. **No benefit shown.** With this spread a true gain of about 0.045 would probably have been seen.

The nine largest losses read by hand show two limits of the measurement (only losses were read, so gains may be affected as well):
- click #107: the `lessons` answer describes exactly the real fix, but no patch resulted, so it scores 0.
- python-on-whales #196 and #220, click #412: a reasonable fix written in another way loses more than half of the score.

83 of the 110 real commits also changed tests, so those tests can score fixes by behaviour (next section).

## Scoring by the real fix's tests (2026-12-28)
```
tm kbtests pallets/click --result runs/kbcompare/click_lessons.json     # a saved run: needs Docker, no Claude calls
tm kbcompare ... --run-tests                                            # or directly after a run
```
`timemachine/fixtests.py` puts the real fix's test files on top of the patched code and runs the test suite in a container without
network, capabilities or a Docker engine (three images: Python 3.12, 3.9 and 3.7 with libraries of that time).
- `must_fix`: tests that failed in 3 of 3 runs before the real fix and passed in 5 of 5 after it. `must_keep`: tests that always passed.
- A patch solves the issue when all of them pass. A failure is run a second time, because some tests of click fail at random.
- An issue without a `must_fix` test cannot be judged and is left out for every arm.
- Check of the judge: the real fixes, passed in as if a model had written them, are judged solved in 51 of 51 cases.

| | issues | real fix changed tests | can be judged |
|---|---|---|---|
| python-on-whales | 61 | 47 | 17 (most of its other tests need a running Docker engine) |
| click | 49 | 36 | 34 |
| together | 110 | 83 | 51 |

What was decided once per issue is remembered in `data/<slug>/fixtests.json` (delete it after changing the images or the rules).

The saved patches of the lessons run (50 issues: click #2522 has no usable `lessons-shuffled` answer):

| solved | none | lessons | lessons-shuffled |
|---|---|---|---|
| python-on-whales (17) | 8 | 7 | 6 |
| click (33) | 5 | 6 | 6 |
| together (50) | 13 (26%) | 13 (26%) | 12 (24%) |

Lessons against none: 1 better, 1 worse, 48 the same. The older python-on-whales runs, same 17 issues: index 5, wiki 6, shuffled 6,
more 9, files 9, wiki+files 9. **No benefit of the knowledge base with this score either.** So few issues differ between arms that
the printed intervals are too narrow to lean on, and only a large effect could be seen.
A test can require a name or a message that only the real fix has, so a good fix can still fail; this is the same for every arm.

## One retry for a patch that does not apply (`--retry`)
An edit is dropped when its search text does not match the file exactly once. With `--retry`, Claude sees its own answer and what
did not match, and answers once more, in every arm. It learns nothing about the real change. The second answer is kept only if it
gives a patch and no more edits fail than before. No answer to the retry (error, cost cap) = the task does not count.
Off by default, so saved answers stay comparable.

Live on the lessons run (2026-12-28, `runs/kbcompare/pow_retry.*`, `click_retry.*`): 39 retries, $0.05, 0 errors, 0 leaks.
18 retries gave a patch that was kept (17 applied completely), 21 did not.

| | none | lessons | lessons-shuffled |
|---|---|---|---|
| wrote a patch (109 issues), before -> after | 0.853 -> 0.872 | 0.835 -> 0.853 | 0.835 -> 0.862 |
| patch_f1 (109 issues), before -> after | 0.252 -> 0.255 | 0.224 -> 0.226 | 0.238 -> 0.239 |
| solved by the real tests (50 issues), before -> after | 13 -> 13 | 13 -> 13 | 12 -> 12 |

patch_f1, lessons minus none: -0.028 [-0.059, +0.001]. **The retry solves no further issue and the comparison does not change.**
In 14 of the 21 failed retries Claude wrote no edits, usually saying that the file or code it needed was not among what it was shown.
Among the judged issues that Claude alone did not solve (37), it opened a right file but saw only a part of it (files over 300
lines) in 29, did not open a right file in 5, and saw the whole file in 3. Large files may simply be harder, so this does not prove
that the missing code is the cause, but it is the first thing to test.

## KB v2 (`kb2`, 2026-12-28)
```
tm kbcompare pallets/click --from 2014-01-01 --to 2026-12-01 --arms none,wiki,ask,kb2,kb2-shuffled --llm dry-run
python runs/kbcompare/kb2_relevance.py data/spacetelescope__jwst 2025-10-01 2026-12-01 --limit 20     # free, a stand-in answers
```
Reading what the wiki sends showed three problems: typo and version commits, no real code, and no way to ask for more.
- **Noise out, and nothing when nothing fits** (`kb/precedents.py`): commits about typos, style and versions, build-server files and
  commits with more than 15 source files are never shown. Commits are scored 0 to 5; below 2.5 a commit is left out.
- **Real code**: up to three past changes with the hunks closest to the task, and who calls or tests the functions Claude chose.
- **Asking once** (`kb/lookup.py`): with the patch request Claude may name up to four functions or files instead of answering. It
  gets them as they are at T and is asked again. This is the only way to more code; there is no third request.

`kb2` against `none` would mix two effects, so "KB v2 helps" is printed only when it beats `ask` AND `kb2-shuffled`.

**How past changes are chosen.** 184 jwst issues whose real fix changes a named function; share of the three commits shown that changed
the same function. Rules were tried on every other issue and checked on the rest:

| ranked by | tried on | checked on |
|---|---|---|
| words of title and text in the message and its issues | 34% | 21% |
| words in the changed lines | 30% | 25% |
| latest commits on the files the code search found | 26% | 21% |
| all five signals, equal weight (used) | 44% | 42% |
| five signals, best weights of the first half | 48% | 39% |

Three random commits out of the same pool: 7%.

**What reaches the prompt**, 77 jwst issues (partly the same as above), when the right files were picked. "New words": of the words in the lines
the real fix added that are neither in the task nor in the files shown, the share found in the knowledge:

| | characters | new words |
|---|---|---|
| index | 483 | 1.4% |
| wiki | 4,412 | 8.1% |
| shuffled (wiki placebo) | 4,186 | 9.1% |
| kb2 | 5,414 | 15.1% |
| kb2-shuffled | 5,415 | 11.0% |

kb2 minus wiki: +7.1 points [+2.3, +12.2], with a text about a fifth longer. kb2 minus its placebo: +4.2 [-0.9, +10.2], so this is **not proven**.
The wiki holds no more of these words than unrelated wiki text.

The same on the two test projects (all their issues with one answer per version; looked at once, nothing was changed after it):

| new words / names a function the fix changed | wiki | shuffled | kb2 | kb2-shuffled |
|---|---|---|---|---|
| click (43) | 11.4% / 93% | 11.0% / 49% | 18.3% / 77% | 16.0% / 33% |
| python-on-whales (51) | 8.7% / 94% | 12.0% / 39% | 15.6% / 71% | **23.1%** / 27% |

On python-on-whales the unrelated changes hold MORE new words. The measure favours unrelated text: similar changes share their words with
the files shown, and those words do not count as new. So it cannot decide whether KB v2 is better than its placebo. The wiki names the
right function so often because it lists the functions of a file. Whether Claude's patches get better is measured below.

**Dry run**, all 110 issues, 0 leaks, also in the patch requests (checked with the stand-in). Estimated live cost if Claude always asks: click $0.45, python-on-whales $0.43.

### Live result: 110 issues, five versions, Haiku 5.5
$0.66 (748 calls), 0 errors, 0 leaks, every issue answered in every version. Files: `runs/kbcompare/pow_kb2.*`, `click_kb2.*`, `*_kb2_tested.json`.

| | none | wiki | ask | kb2 | kb2-shuffled |
|---|---|---|---|---|---|
| patch_f1 (110 issues) | 0.251 | 0.236 | 0.314 | **0.333** | 0.320 |
| wrote a patch | 0.855 | 0.855 | 0.964 | 0.936 | 0.936 |
| right file first (hit@1) | 0.782 | 0.782 | 0.782 | 0.755 | 0.773 |
| solved by the real tests, python-on-whales (17) | 8 | 6 | 9 | 10 | 9 |
| solved by the real tests, click (34) | 5 | 5 | 9 | 8 | 6 |
| solved, together (51) | 13 | 11 | **18** | **18** | 15 |

| patch_f1, both projects | difference | 95% interval |
|---|---|---|
| ask minus none | +0.063 | [+0.028, +0.105] |
| kb2 minus none | +0.082 | [+0.040, +0.133] |
| kb2 minus wiki | +0.097 | [+0.054, +0.147] |
| kb2 minus ask | +0.019 | [-0.015, +0.056] |
| kb2 minus kb2-shuffled | +0.013 | [-0.022, +0.047] |

- **Asking for missing code helps.** `ask` solves 5 issues that `none` does not and loses none (sign test p = 0.06; patch_f1 is the clearer
  evidence). The gain is where Claude asked: 48 issues, patch_f1 0.116 -> 0.258. On the 62 where it did not ask: 0.356 -> 0.358.
- **No benefit of the KB shown on top of that.** `kb2` beats `none` and the wiki, but not `ask` or its placebo. Against `ask`: 2 issues
  gained, 2 lost. On click alone it beat the placebo in patch_f1 (+0.034 [+0.003, +0.071]), on python-on-whales it did not (-0.003).
- **Unrelated past changes may do harm**: `kb2-shuffled` solves 1 issue that `ask` does not and loses 4. Too few to be sure.
- On click the KB made Claude pick the wrong file first more often (4 issues worse, 1 better, against `ask`): the past changes in the
  file-picking request do not help.
- Many pairs are compared here, so an interval that barely excludes 0 is weak evidence.

## Everything at once, without saving tokens (`full` and `max`, 2026-12-30)
```
tm kbcompare pallets/click --from 2014-01-01 --to 2026-12-01 --arms none,ask,full,max --llm dry-run
```
What is the best score this setup can reach with Haiku? `timemachine/fullcontext.py`:
- **Whole files, never cut**, closest to the task first, up to 200,000 characters (`--code-chars`). The rest is listed with the names it
  defines, and Claude can ask for it. No separate file-picking step.
- **Any number of requests** (at most 30 turns, against endless loops). Claude keeps its own reasoning between turns.
- It hears when an edit does not apply or a file no longer parses, up to 5 times. It never hears anything about the real fix or its tests.
- `max` adds, in one prompt: similar past changes with code, lessons, wiki, index facts, files that similar work changed, dated notes.
- Both get exactly the same files and rules, so **`max` minus `full` is the effect of the KB**. There is no placebo for `max`; a gain over
  `full` could still come from more text of any kind.

**Price of long prompts.** Haiku 5.5 costs 5x for a request over 100,000 tokens, text from the prompt cache included. The gateway did not
know this; it does now, also for `--max-cost`. No earlier run had such long prompts. This is why the first prompt stays below that line.

**Checks without paid calls**: all 110 issues with a stand-in that asks for a search, a definition, history, an issue, wiki pages and files:
1,320 conversation requests, 0 leaks, 0 refused. First prompt about 67,000-70,000 tokens in `full` and 81,000-83,000 in `max`; 4% of
the requests passed 100,000. Estimated live cost: click $2.63 by the dry run ($2.16 with the stand-in), python-on-whales $3.41 ($2.88). Both
assume long answers and 5 to 6 turns each. With a cap of $2 per project a run may therefore stop before the last issues; answers are
saved, so it can be continued. 

### Live result: click, 49 issues, Haiku 5.5
$0.84 ($0.09 of it for a first check of 3 issues), 0 errors, 0 leaks, every issue answered in every version. python-on-whales has not been run.
Files: `runs/kbcompare/click_max.*`, `click_max_tested.json`.

| | none | ask | full | max |
|---|---|---|---|---|
| solved by the real tests (34) | 5 | 9 | **11** | 10 |
| patch_f1 (49) | 0.173 | 0.221 | **0.277** | 0.256 |
| right file first (hit@1) | 0.816 | 0.816 | 0.939 | 0.939 |

| patch_f1 | difference | 95% interval |
|---|---|---|
| full minus none | +0.104 | [+0.050, +0.168] |
| full minus ask | +0.056 | [+0.007, +0.111] |
| max minus full | -0.021 | [-0.065, +0.014] |

- **Whole files are the best setup so far.** `full` solves 6 issues that `none` does not and loses none (sign test p = 0.03); against `ask`
  it gains 2 and loses none, which is too few to be sure.
- **The whole KB adds nothing to it**: `max` solves the same issues as `full` except #2516, which it loses.
- hit@1 is not a fair comparison here: `full` and `max` are scored on the files they really changed, the others on the files they planned to change.
- Unlimited requests were hardly used: 38 of 49 conversations in `full` and 42 in `max` ended after one answer. Most issues had what they needed.

**Why 23 judged issues still fail in `full`** (one reading of the patches against the real tests):
- 3 patches pass every test of the real fix but break one other test (#420, #1394, #3105).
- Several look like reasonable fixes under another name or design than the test demands: `get_invalid_choice_fail_message` instead of
  `get_invalid_choice_message` (#2621), `hide` instead of `hidden` (#2609), a limit in seconds instead of steps (#676). No context
  available at T can reveal such a name, so the test score has a ceiling well below 34 on click.

## Limits
- Line overlap punishes a correct fix that is written differently; the test score does not, but only 51 of the 110 issues have it.
- Small samples: with 61 tasks only a large effect will be visible.
- The placebo is about 10% shorter than the wiki block, and it can name a right file by chance (last column).
- `--kinds pr` works, but pull-request comments can name the changed files (`docs/summary_report.html`).
