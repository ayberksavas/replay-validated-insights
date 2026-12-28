# Ground truth (oracle) per output

Window W (default 180 days) after T. Implemented in `timemachine/groundtruth.py`.

| Output | Status | Positive when | Weakness |
|---|---|---|---|
| 1 Risky change | done | flagged commit is blamed (SZZ: `git blame -w` on lines a fix deleted/changed, in `fix^`, skipping test/doc files) by a fix commit in (T, T+W] | fix detection by message keywords or closing a `bug`-labeled issue; SZZ is noisy on refactors/whitespace/moves |
| 2 Missing tests | done (heuristic) | flagged commit touched no test files AND later a test commit touches a file with a matching stem, or a later fix touches the same source files | stem matching is crude; no real coverage data |
| 3 Similar past issue | done (partial) | new issue later says "duplicate of #N" (comment/body) and N is in the top-k returned | misses `marked_as_duplicate` targets and cross-references; hit rate only measured on issues that have a duplicate target |
| 4 Similar bug from diff | TODO | diff resembles past bug-introducing change AND flagged change is later confirmed buggy (Output 1 truth) or fix commit references the matched bug | needs diff-similarity predictor |
| 5 Outdated docs | TODO | doc updated in later commit to match flagged change, or a doc issue is opened | |
| 6 Test/build time regression | TODO (stretch) | needs CI data (Input 5) | most public repos lack it |
| 7 Requirement vs impl | TODO | linked issue reopened, follow-up says incomplete, or change reverted | noisy; manually review ~30 cases |

Metrics: precision, recall, F1, lead time (fix ts minus T). Baselines: random, largest-change (size only), most-changed-files.

**Meta-change-aware SZZ (`--szz meta`).** Basic SZZ blames whoever last touched a line, so a commit that only
reformatted or moved code takes the blame for bugs it carried along (in jwst about half of the "bugs" only the
formula caught were renames, moves or reformats). With `--szz meta` the blame follows lines moved or copied between
files (`git blame -M -C`) and skips commits whose removed and added code lines are the same once whitespace, quotes,
commas and brackets are dropped (`--ignore-rev`; `gitutil.is_meta_change`). The rule was fixed before any results
were looked at; the oracle and the sandbox use the same one. Default stays basic, so earlier results are unchanged.

**Output 1 favours big commits.** SZZ blames the commits that wrote the lines a later fix changes, so a commit that
writes more lines collects more blame whether or not its logic is wrong (jwst: 2.5% of commits under 10 changed
lines are labeled buggy, 24% of those over 300). Two guards against reading that as skill:
- `largest_change`: ranks commits by code lines changed and nothing else. A predictor has to beat it, not only random.
- same-size ranking (`metrics.same_size`, in every replay result as `output1_risky_change.same_size`): among a buggy
  and a clean commit of the same replay point whose sizes are within 2x, how often the buggy one ranks higher;
  0.5 = coin flip, with a 95% interval from resampling the buggy commits. Saved runs are rescored with
  `python -m timemachine.metrics run.json --db data/<slug>/tm.db` (newer runs log the sizes themselves).

Spec also requires a memorization check (repos/periods after the model's training cutoff).

## Strict labels (`--labels strict`, opt-in; default `keyword` is the table above)
The keyword rule counts style, docs and CI "fixes", and SZZ then blames mass mechanical commits. Strict labels drop both.
The rule was written after inspecting jwst labels and after seeing that size alone beat the other methods under keyword
labels, so it is not blind to those results. It was fixed before any strict score was computed, and applies to every method.

A **fix** commit does not count if (unless it closes a `bug`-labeled issue, which always counts):
- its subject names style, typos, spelling, flake8, PEP 8, lint, formatting, docstrings, docs, changelog, CI, workflows,
  Jenkins, GitHub Actions or Read the Docs; or
- it changes no source file (by extension, outside test and doc files).

A commit is not counted as **bug-introducing** if:
- its subject names code style, spelling, typos, flake8, PEP 8, lint, formatting or running black/isort; or
- it changes more than 50 source files.

`python -m timemachine.funcrisk` (docs/FUNCTION_RISK.md) always uses strict labels.

Output 2 uses the same fix rule. The knowledge base's own fix detection (heuristic features, prompts) is unchanged.

**Named labels** (`--labels named`): a commit is bug-introducing only if a later commit message names it as the cause
("Regression in <sha>", "Bug in <sha>", "Fixes: <sha>", "bugfix for <sha>"; not "Fixed in <sha>", which names the fix). No blame, so no bias toward large commits. Bugs nobody wrote
down are missed; it needs a project with that habit (Django, portage, yt-dlp and meson: over 100 each; click: 3; python-on-whales: 0).
