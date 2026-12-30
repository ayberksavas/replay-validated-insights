# Which past commit caused this bug?

**The first use where the knowledge base clearly helps.** Given a bug report, it ranks the commits of the year before by how
likely each one caused the bug. The answer is only in the history, so reading more of the current code cannot replace it. No LLM.

    python -m timemachine.culprit find data/yt-dlp__yt-dlp "[Version 2023.01.02] /etc/yt-dlp.conf is not loaded" --at 2023-01-05

## Why this task
Knowledge base text did not help Claude fix issues (docs/KB_COMPARE.md). Of 3,251 names in the added lines of 108 real fixes (click,
python-on-whales), 92% were already in the code, 5.5% were new and 1.5% existed only in the history. A fix needs the code; "what
broke this?" needs the history.

## Result on real bug reports (2026-12-30)
115 GitHub issues of yt-dlp, meson and qutebrowser, filed before the fix. Truth: the fix names the commit at fault. Each
question has 440 to 3,103 candidate commits (median about 1,300). Each project was ranked by a model that learned only from other projects.

| | first guess | top 5 | top 10 |
| --- | --- | --- | --- |
| git: commit messages | 11% | 25% | 32% |
| git: code search, then the log of those files (title + text) | 16% | 30% | 42% |
| the same with the title only | 17% | 43% | 52% |
| git facts with learned weights (138 rows, see below) | 21% | 36% | 46% |
| knowledge base, weights set by hand | 25% | 41% | 50% |
| **knowledge base, learned** | **41%** | **56%** | **63%** |

**Corrected on 2026-12-30: 115 reports, not 138.** A report closed by two or three fixes was counted once per fix (138 rows). Every report
now counts once: `python runs/culprit/recount.py` does it from the saved places, `runs/culprit/recount.txt` has the full tables, and
`questions()` merges such reports from now on. The conclusions did not change. `result.txt`, `ablation.txt` and `runs/api_2026_12/culprit_*.txt`
are the original output over 138 rows. The checks in `ablation.txt` cannot be recounted, because their places were not saved.

- **Stop rule passed.** Written down before (`runs/culprit/PLAN.txt`): 5 points over the git search and 30% in the top 5. It is 26 points
  over that baseline (95% interval 17 to 35). Against the stronger title-only search it is 13 points (3 to 23).
- **73 reports nobody had looked at before:** top 5 60%, against 30% and 48% for the two git searches. The gap to the
  title-only search is 12 points there (0 to 25), so that comparison alone is not certain.
- **It is the knowledge base, not only the learning** (138 rows): git facts with the same learning reach 36%. Without the changed code
  and the changed functions of each commit, the knowledge base falls from 54% to 46%.
- Without the 20 rows whose report names the commit itself: 53%. (Commit names are removed from every report anyway.)
- **By project, top 5 against the title-only search:** yt-dlp 62% / 47% (76 reports), qutebrowser 57% / 29% (14), **meson 36% / 36% (25): no gain there.**

On the titles of 627 later fixes, over five projects, it is 67% against 54%. Those are easier: they are written once the cause is known.

## How it works
Every commit is indexed by its message, the words and functions it changed, its files, its size and shape. For a report it measures:
matches of the title and of the whole text with each of these, files of the code at that time that hold the rarest words, functions and
files named in the text, the release the reporter runs, and the age of the commit. The weights are learned from known culprits against
random other commits. (Learning against look-alikes taught it to distrust matching words: 61% instead of 69% on fix titles.)

## Limits
- Only bugs whose culprit the developers named, in reports that a fix closed. Bugs with an unclear origin may be harder.
- 12 of 150 rows are left out: the named commit is newer than the report or more than a year older.
- GitHub gives the latest text of a report; an edit after the diagnosis could help every method.
- The baselines in the table above are fixed searches. Claude with git does better, see below.
- The checks with git facts and without parts of the knowledge base were done after the result was known.
- `find` uses weights learned on all five projects, so on their old reports it looks better than the table.

## Reproduce
Reports are in `data/<slug>/culprit_reports.json` (not in git: they are other people's texts). With them:

    python -m timemachine.culprit test data/django__django data/gentoo__portage data/mesonbuild__meson data/yt-dlp__yt-dlp data/qutebrowser__qutebrowser

## With Claude (Haiku 5.5, 2026-12-30)
`python -m timemachine.culprit_llm`, the same 115 reports, plan written first (`runs/api_2026_12/PLAN.txt`):

| | first guess | top 5 | per 1,000 reports |
| --- | --- | --- | --- |
| plain LLM: every commit subject of the year in one prompt | 34% | 53% | $4.00 |
| Claude searches git itself | 45% | 59% | $0.59 |
| 20 best of the git search, ordered by Claude | 39% | 56% | $1.22 |
| 20 best of the knowledge base, ordered by Claude | **48%** | **62%** | $1.56 |
| knowledge base list, and Claude searches git too | 43% | 61% | $0.60 |
| knowledge base alone, no LLM | 41% | 56% | $0 |

A report that Claude was asked more than once counts as the average of its answers.

- Main comparison, knowledge base list against git list: +6.1 points in the top 5 [-3.0, +15.2]. **Not shown.** On the first guess it
  is ahead (+9.6 [+1.3, +18.3]), which was not the measure chosen beforehand.
- **Claude searching git itself is as good** (+3.0 points [-7.4, +12.6] for the knowledge base list) and cheaper. What the knowledge base offers is
  nearly the same quality without any LLM.
- More thinking (medium effort) did not help. Haiku may remember some of these public bugs.

## Next
Give Claude the knowledge base as a search tool, and collect more reports: 115 cannot settle a difference of 5 points. `docs/FUTURE_PLAN.md`.
