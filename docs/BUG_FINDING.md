# Finding bug-introducing commits better than the heuristic

**`kb_bugs` is the current best bug finder.** It learns from past bugs of several projects what a bug-introducing commit
looks like. No LLM, no cost. Tested on five projects, each with a model fitted only on the other four:

| bugs caught in the top 20% | bugs | size | kb_heuristic | kb_change | **kb_bugs** |
| --- | --- | --- | --- | --- | --- |
| portage | 352 | 168 | 131 | 161 | **182** |
| Django | 219 | 100 | 89 | 109 | **110** |
| yt-dlp | 194 | 69 | 78 | 76 | **99** |
| meson | 76 | 35 | 34 | 28 | **38** |
| qutebrowser | 38 | **21** | 17 | 20 | 20 |
| **all** | **879** | 393 | 349 | 394 | **449** |
| AUC, all | | 0.712 | 0.685 | 0.712 | **0.740** |
| same-size AUC, all | | 0.519 | 0.556 | 0.532 | **0.624** |

- Against size: share caught +0.064 (95% interval 0.037 to 0.090), same-size AUC +0.105 (0.071 to 0.140).
- Against the heuristic: share caught +0.114 (0.081 to 0.145). Same-size AUC is 0.61 to 0.64 in every project.
- **What it learned:** beyond size, riskier commits touch many separate places, add branches and returns, and come with a long
  message, tests and docs (big new behaviour). Cleanups, version bumps, new files and changes that are mostly text are safer.
- **Two projects outside the training set, blame labels** (which favour big commits). click: 58 of 117, size 59, heuristic 50.
  python-on-whales: **25 of 67, worse than size (32) and the heuristic (30)**. It is not better everywhere.
- **Past-fix counts** and other history facts were tried in the same setup. On their own they beat size a little (409 vs 386 on
  878 bugs); on top of the change facts they added almost nothing (AUC 0.741 vs 0.736), so `kb_bugs` leaves them out.
- **How blind is it?** The weights for a project never saw it. The list of facts was drawn up while working on Django, and
  the choice of the simpler model was made after seeing all five results. With that choice also made only on the other four
  projects, a prototype caught 433 of 878 (size 386). Models may learn from other projects' later years.
- It still misses about half the bugs at a 20% review budget.

Reproduce (35 s), and add `--write` to refit the stored weights:

    python -m timemachine.learnbugs data/django__django:2020-01-01:2025-07-01 data/gentoo__portage:2011-01-01:2025-12-01 \
      data/mesonbuild__meson:2018-01-01:2025-12-01 data/yt-dlp__yt-dlp:2021-01-01:2025-12-01 data/qutebrowser__qutebrowser:2014-01-01:2025-12-01

# Haiku on the same benchmark (2026-12-30)
60 months, 4,356 commits, 193 named bugs (`runs/api_2026_12/risky.py`). Caught in the top 20%: size 91, `kb_heuristic` 79, `kb_bugs` 103, Haiku 104,
both 104. AUC 0.715 / 0.676 / 0.737 / 0.766 / 0.774. Haiku catches no more bugs, but orders commits of the same size better (0.709 against 0.622).

**What our token savings save:** one request per commit with its whole diff cost $0.293 per 1,000 commits, our packets of 20 cut diffs $0.046 (6.3x less).
On the 55 months both finished, 163 bugs: 94 against 90 caught, a difference within chance (-11% to +6%). Reading only the 30% that `kb_bugs` ranks
highest caught 106 of 193 for about $0.014 (found after the fact).

# Earlier step: `kb_change`

`kb_change` replaces the hand-set risk formula with weights learned from past bugs. No LLM, no cost.

    python -m timemachine.bugbench data/django__django --labels named --from 2020-01-01 --to 2025-07-01

**In short:** in a blind test on four new repositories `kb_change` beats the heuristic by a little and does not beat commit
size. The larger win on Django did not carry over.

## Two changes that mattered
1. **Clean labels.** Blame-based labels favour big commits. Django developers often write down the culprit
   ("Regression in <sha>"), so `--labels named` uses only that: no blame, 219 bugs in the test years instead of a few dozen.
2. **Score at landing.** Fixes often come within days. A monthly look never sees those bugs, so each commit is scored when
   it lands, with the knowledge base as it was then, and ranked within its 30 days.

## The predictor
Five facts per commit, each as its rank among the candidates: changed lines, added lines, share rewritten, test lines
changed, code files. The weights come from 158 named bugs among 7,877 Django commits that landed before 2019. More new code
and larger test changes mean more risk (big new behaviour); rewriting existing lines means slightly less.

## Results (2026-12-23)
Caught = bugs among the top 20% of each month. AUC: 0.5 is a coin flip. Same size = commits within 1.25x in lines.

| | Django 2020 to mid-2025, `named`, 219 bugs | click, `strict`, 117 bugs | python-on-whales, `strict`, 67 bugs |
| --- | --- | --- | --- |
| caught: size | 100 | 59 | 32 |
| caught: kb_heuristic | 89 | 50 | 30 |
| caught: **kb_change** | **109** | 58 | 32 |
| AUC: size / kb_heuristic / kb_change | 0.734 / 0.691 / **0.755** | 0.807 / 0.783 / 0.811 | 0.803 / 0.788 / 0.801 |
| same-size AUC: size / kb_heuristic / kb_change | 0.513 / 0.571 / **0.620** | 0.550 / 0.563 / 0.549 | 0.502 / 0.509 / 0.538 |

- **Django:** beats the heuristic (share caught +0.09, 95% interval 0.04 to 0.14; AUC +0.06, 0.03 to 0.10). Against size, AUC
  is slightly better (+0.02, 0.00 to 0.04) and same-size AUC clearly better (+0.11, 0.04 to 0.17); the extra bugs caught are
  not beyond chance (+0.04, -0.02 to 0.10).
- **click and python-on-whales** (never used for tuning): ahead of the heuristic on both, but within chance, and level
  with size. Their labels come from blame, which rewards size.

## How it was chosen, and what that means for the numbers
- The first model, picked on 2015-2018, used history counts. On the sealed 2020+ years it only tied the heuristic (85 vs 86 of
  206). The model without history, run beside it as a control, won (108). `kb_change` is that control, so the Django row is
  not a fully blind test of the choice. The weights themselves never saw 2020+.
- **History counts went stale.** "Changed or fixed often" separated same-size Django commits until 2018 (AUC 0.65) and not after
  2020 (0.52). That is why adding them made the learned model worse.

## Blind test on four new repositories (2026-12-23)
The plan was written down before any score: `kb_change` and the benchmark unchanged, `named` labels, repositories with at
least 50 named culprits (wagtail had 18 and was left out), from the year named culprits become regular to 2025-12-01. The
label rule was first extended to `Fixes: <sha>` and "bugfix for <sha>", which these projects use; Django's result is the same.

| bugs caught in the top 20% | bugs | size | kb_heuristic | kb_change |
| --- | --- | --- | --- | --- |
| portage, from 2011 | 352 | **168** | 131 | 161 |
| yt-dlp, from 2021 | 194 | 69 | **78** | 76 |
| meson, from 2018 | 76 | **35** | 34 | 28 |
| qutebrowser, from 2014 | 38 | **21** | 17 | 20 |
| **all four** | **660** | **293** | 260 | 285 |
| AUC, all four | | 0.708 | 0.684 | 0.703 |
| same-size AUC, all four | | 0.520 | **0.553** | 0.514 |

- **Against the heuristic:** share caught +0.038 (95% interval 0.003 to 0.073). Small, and it comes from portage; on yt-dlp and
  meson `kb_change` catches fewer.
- **Against size:** no gain (-0.012, -0.043 to 0.017). Among commits of similar size `kb_change` is a coin flip here, so
  outside Django it works as another measure of size.
- **The heuristic** loses to size overall, but is the only one above chance among similar sizes (0.553, 0.517 to 0.589).
  Its history facts carry a little information that size does not.

## Next
A blind test of `kb_bugs` on new projects whose developers name the culprit. Beyond that, commit facts say where to look, not
what is wrong: finding the other half needs checking the code itself.
