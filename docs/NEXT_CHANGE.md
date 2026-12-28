# Output 8: predicting the next code change

An extension beyond the outputs in `PROJECT.pdf`: given what developers wrote down *before* a change
(an issue, or a pull-request description), predict where the code will change and write the change.
The time machine checks the prediction against the commit that really landed.

## Task
A task is a real commit C on the main line (first-parent history of the default branch) that changes at
least one code file (not a test or doc file), and whose intent was written before C:
- **issue**: an issue C closes: "fixes/closes/resolves #N" in C's message or in the description of the
  pull request C came from (`(#123)` in the subject), or a GitHub `closed` event naming C.
- **pr**: otherwise, the pull request C came from (title + description).

At T = C's time minus one second:
- each sandbox receives only the task's kind and number; it reads the title, description and the
  comments written so far from its own store (so nothing after T);
- the sandbox's `code/` folder is a git repo checked out at the last main-line commit at or before T,
  holding no objects after T. The host also checks that this commit is an ancestor of C and is not C;
- the predictor returns ranked file paths and, optionally, a patch.

## Ground truth and metrics (`nextchange.py`, host only)
| Metric | Meaning |
| --- | --- |
| hit@1, hit@3 | a file C really modified is the first guess / in the top 3 |
| recall@5 | share of C's code files found in the top 5 |
| MRR | 1 / rank of the first correct file |
| line precision / recall / F1 | changed lines of the predicted patch vs C's changed lines (whitespace-normalized, blank and bracket-only lines ignored); only for predictors that write patches |

New files created by C cannot be ranked (they do not exist at T) but still count in recall.

## Predictors
| Predictor | How it predicts |
| --- | --- |
| random | random code files at T |
| most_changed_files | code files changed most often so far, ignoring the task |
| kb_heuristic | BM25 from the task's words to the code at T (paths weigh 3x), a file named in the task first, earlier bug fixes as a tie-breaker |
| claude_insight | the heuristic's top 8 files go to Claude with only path, size and defined names; Claude picks up to 3 and says where. Then its top 2 files (whole if <= 300 lines, else the parts around the named functions) go to Claude, which writes search/replace edits. The sandbox applies them and returns the diff |

Token levers: shortlist from BM25 (Claude never sees the whole repo), outline-only localization, patch
request with 1-2 files or excerpts, JSON-schema output, cached system prompts, response cache, budget.
Effort `low` for localization, `medium` for the patch. Without an API key Claude is not called and
`claude_insight` returns the heuristic's ranking (no patch).

## Results: python-on-whales, 61 issue tasks, live Claude Haiku 5.5 (2026-11-11)
`tm nextchange gabrieldemarmiesse/python-on-whales --from 2020-08-01 --to 2026-11-01 --kinds issue --llm live --model claude-haiku-5-5 --token-budget 1500000`

| 61 issue tasks | random | most_changed_files | kb_heuristic | claude_insight (Haiku 5.5) |
| --- | --- | --- | --- | --- |
| hit@1 | 0.082 | 0.082 | 0.459 | **0.738** |
| hit@3 | 0.164 | 0.311 | 0.738 | **0.836** |
| recall@5 | 0.167 | 0.349 | 0.659 | **0.740** |
| MRR | 0.138 | 0.251 | 0.606 | **0.786** |
| patch changed-line F1 | | | | 0.385 (47 tasks with a patch) |

- Claude got 19 first guesses right that the heuristic missed, and lost 2 the heuristic had right.
- 92 search/replace edits applied, 12 dropped (their `find` text did not match the file exactly once).
- Several patches equal the real fix line for line, e.g. issue #78 (`volumes_from: Optional[str]` to
  `Optional[List[str]]`), #175 (`extra_hosts` type), #216 (`entrypoint` field).
- Real usage: 116 API calls (+6 answered from the response cache), 348k input tokens, 90k cache-read
  tokens, 64k output tokens: **$0.07**, 517 s. The same tokens on Opus 5.5 would cost about $2.7 before
  any extra thinking.
- Per-task view with Claude's patch next to the real diff: `data/<owner>__<repo>/nextchange_report.html`
  (`--html` to choose the path).

`--kinds pr` (every main-line commit with a linked PR or issue, described by its PR; 397 mined, 2 skipped
because the snapshot at T was not an ancestor of the commit):

| 395 PR tasks | random | most_changed_files | kb_heuristic |
| --- | --- | --- | --- |
| hit@1 | 0.033 | 0.109 | 0.435 |
| hit@3 | 0.104 | 0.342 | 0.691 |
| recall@5 | 0.100 | 0.363 | 0.636 |
| MRR | 0.088 | 0.268 | 0.580 |

The PR tasks have not been run live. Dry-run estimate: about 2.1M prompt tokens (vs 13.3M naive); real
input tokens came out about 2x the 4-chars-per-token estimate on the issue run, so expect ~$1-2 on
Haiku 5.5 and far more on Opus 5.5. Use `--limit` and `--token-budget`.

## Does the knowledge base help? `kb_history` (2026-12-23, no LLM, $0)
`kb_history` treats every past commit as a document (its message plus the issues and pull requests it names) that
points at the files it changed. The 20 past commits most like the task vote for their files, and the votes are added to
`kb_heuristic`'s match of the task's words against the code. Commits that touch more than 15 code files are left out.

The weight of the votes (0.25, 0.5 or 1.0) was chosen on the earliest 40% of the python-on-whales tasks; the table is
the latest 60%. (A first run of all 395 tasks with weight 1.0 had already been seen when the split was made.)

| 237 later tasks | kb_heuristic | kb_history (0.5) |
| --- | --- | --- |
| hit@1 | 0.426 | **0.494** (33 gained, 17 lost, exact McNemar p = 0.03) |
| hit@3 | 0.692 | 0.709 |
| a right file in the top 8 (what Claude can choose from) | 0.823 | 0.869 |
| recall@5 | 0.623 | 0.676 |

- **It is the content, not busy files.** Placebo, all 395 tasks, weight 1.0: when each past commit points at the files of
  another random commit, hit@1 falls to 0.246; with the real links it is 0.499 (kb_heuristic: 0.438).
- **The gain is in pull-request tasks** (195 later ones: 0.405 -> 0.508). The 42 later issue tasks do not improve
  (0.524 -> 0.429, 2 gained, 6 lost, p = 0.29). A PR description is written with the change at hand, so it sounds like
  commit messages; read PR scores as "find the files this description is about".
- One repository only: click has no GitHub data on this machine, and jwst is not here.
- `tm nextchange --change-history` gives Claude this shortlist instead of `kb_heuristic`'s. It has not been run live.

## Not done
- A live run on Opus 5.5, and on the 395 PR tasks.
- Running the repository's tests on the predicted patch (needs a container per task, e.g. the Docker mode).
- Tasks are biased to commits whose message or PR links an issue; edited issue text is the latest version.
