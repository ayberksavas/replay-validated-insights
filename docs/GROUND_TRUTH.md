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

Metrics: precision, recall, F1, lead time (fix ts minus T). Baselines: random, most-changed-files. Spec also requires a memorization check (repos/periods after the model's training cutoff).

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

Output 2 uses the same fix rule. The knowledge base's own fix detection (heuristic features, prompts) is unchanged.
