# Findings and demo guide

30 December 2026. Sources of the numbers: `docs/CULPRIT.md`, `docs/BUG_FINDING.md`, `docs/KB_COMPARE.md`, `docs/NEXT_CHANGE.md`,
`runs/api_2026_12/`. What to try next: `docs/FUTURE_PLAN.md`. Turkish version: `docs/BULGULAR_VE_DEMO.md`.

## In short

- **Time machine:** we replay a project's history step by step. At each step a tool sees only what existed at that moment. We then compare
  its prediction with what really happened.
- **The knowledge base did not help Claude write fixes.** 92% of the names a fix uses are already in the current code; only 1.5% exist only in the history.
- **It does help with "which commit caused this bug?"** Without an LLM, the right commit is in the top 5 for 56% of 115 real bug reports. The best
  plain git search we tried reaches 43%.
- **Learning from past bugs made risky-commit detection better:** 449 of 879 bugs, against 349 for a hand-written formula and 393 for commit size alone.
- **Our token savings are real:** we read the same commits 6 times cheaper than a plain LLM, with no measurable loss in quality.

## 1. What did we try with the knowledge base?

### Helping Claude fix issues (Haiku, click and python-on-whales)
Mostly Ayberk's work. Measure: the patch passes the tests of the real fix.

| Tried | Result |
|---|---|
| Nothing (Claude alone) | 13 of 51 issues |
| Automatic wiki | 11 of 51 |
| Lessons written from past bugs | 13 of 50 (Claude alone: 13, unrelated lessons: 12) |
| May ask once for missing code (no knowledge base) | **18 of 51** |
| The same + code of similar past changes | 18 of 51 |
| Whole files, unlimited requests (click only) | **11 of 34** |
| The same + the whole knowledge base (click only) | 10 of 34 |

**Lesson:** showing more code helped. Adding history on top made no measurable difference. The sample is small, so say "no benefit shown", not
"it does not work".

### Predicting which file will change
- Claude's first guess is right for 74% of 61 issues; our method without an LLM gets 46%.
- Looking at similar past work (`kb_history`) raised the method without an LLM from 43% to 49% on 237 tasks. The gain is only in pull requests, not in issues.

### Finding commits that will cause a bug (no LLM)

| Tried | Result |
|---|---|
| Hand-written formula on history counts (`kb_heuristic`) | 349 of 879, worse than looking at size alone (393) |
| History per function | No reliable gain |
| Learning from Django only (`kb_change`) | Good on Django, did not beat size on four new projects |
| **Learning from the bugs of other projects (`kb_bugs`)** | **449 of 879** |

`kb_bugs` is not better everywhere: on python-on-whales it finds 25 of 67 bugs, while size alone finds 32.

### Finding the commit that caused a bug (no LLM)

| 115 real reports, each with about 1,300 candidate commits | First guess | Top 5 |
|---|---|---|
| Git search (title only) | 17% | 43% |
| Git facts with the same learning (*) | 21% | 36% |
| **Knowledge base** | **41%** | **56%** |

(*) Repeated reports counted more than once; this row could not be recounted (`docs/CULPRIT.md`).

The success rule was written down before the test, and it passed. There is no gain on meson (36% against 36%).

## 2. New API runs (Haiku 5.5, $3.27 in total)

### Run 1: does the knowledge base help Claude find the commit at fault?

| 115 real reports | First guess | Top 5 | 1,000 reports |
|---|---|---|---|
| Plain LLM: every commit subject of the year in one request | 34% | 53% | $4.00 |
| Claude searches git itself | 45% | 59% | **$0.59** |
| Top 20 of the git search + Claude | 39% | 56% | $1.22 |
| **Top 20 of the knowledge base + Claude** | **48%** | **62%** | $1.56 |
| Knowledge base + Claude also searches git | 43% | 61% | $0.60 |
| Knowledge base, no LLM | 41% | 56% | **$0** |

- **The main comparison is not settled:** the knowledge base list is 6.1 points better in the top 5 than the git list (95% interval -3.0 to
  +15.2). The gap is larger on the first guess, 48% against 39% (+1.3 to +18.3), but that was not the measure we chose beforehand.
- **We did not beat a Claude that searches git itself.** 62% against 59% in the top 5 is a tie, and that method is cheaper.
- **The strength of the knowledge base:** it comes close to this without any LLM, for free, in seconds.
- **More thinking did not help.** With medium effort the results stayed the same or dropped ($0.66).

### Run 2: does Haiku add anything to `kb_bugs` on risky commits?

| 60 months, 4,356 commits, 193 bugs | Caught in the riskiest 20% | AUC | Among similar sizes |
|---|---|---|---|
| Size alone | 91 | 0.715 | 0.537 |
| Hand-written formula | 79 | 0.676 | 0.555 |
| `kb_bugs` (free) | 103 | 0.737 | 0.622 |
| Haiku | 104 | 0.766 | **0.709** |
| Haiku + `kb_bugs` | 104 | **0.774** | 0.698 |

(0.5 is a coin flip.) Haiku caught no more bugs, but it ordered the commits better: of two commits of the same size, it is better at telling which
one is buggy.

### Run 3: token savings
The same commits were read in two ways. The result is in the next section.

**A warning for all runs:** the projects are public and Haiku's knowledge goes up to June 2026, so it may remember some of the bugs. This affects every
method that uses Claude, and none of the methods without an LLM.

## 3. What do the token savings gain over a plain LLM?

**Plain LLM:** one request per commit, with the whole diff. **Ours:** the methods below.

| Method | What it does |
|---|---|
| Shorter diffs | Only changed code lines are sent, and long diffs are cut |
| Packing | 20 commits in one request; the instructions are sent once |
| Short answers | Claude returns only an id and a score. Output costs 5 times as much as input |
| Pre-filter | A free method ranks first, and Claude reads only the suspicious commits |
| Prompt cache | Repeated text is read at a 90% discount |
| Saved answers | The same question is never paid for twice: a rerun costs $0 |

### Really measured (Haiku, 4,356 commits)

| | Tokens per commit | 1,000 commits | Bugs caught (the 55 months both finished, 163 bugs) |
|---|---|---|---|
| Plain LLM | 2,510 | $0.293 | 94 |
| **Ours** | **409** | **$0.046** | 90 |

- **6.3 times cheaper.** The difference of 4 bugs can be chance (95% interval -11% to +6%). So there may be a small loss, but no sign of a large one.
- **With the pre-filter as well:** when Haiku reads only the 30% that `kb_bugs` picks, 106 of 193 bugs are caught (104 when it reads everything). The
  cost is about $0.014, **about 21 times cheaper than the plain LLM**. In return the overall order gets weaker (AUC 0.741 instead of 0.774). This
  share was tried after we had seen the result.
- **Prompt cache:** cut the input cost of the Claude that searches git by 59%.

### The gain grows with a larger model
Calculated from the same number of tokens and the list prices, not measured.

| 1,000 commits | Plain LLM | Ours | With the pre-filter |
|---|---|---|---|
| Haiku 5.5 | $0.29 | $0.05 | $0.01 |
| Sonnet 5.6 | $5.85 | $0.93 | $0.28 |
| Opus 5.6 | $11.70 | $1.86 | $0.56 |

**For the instructor:** "With Haiku the difference is a few cents. The real value is that we could afford a large model, or a check on every commit."

## 4. The demo, step by step (about 10 minutes)

No API key is needed. Run the commands in the repository folder, in PowerShell. Times were measured on this computer.

### Step 0. The problem (1 min, no command)
> "Many tools claim to learn from a project's history. But how do you test one honestly? If it can see the future, it can cheat. So we built a
> time machine."

### Step 1. The time machine, live (2 min, runs 15 s)
```powershell
.venv\Scripts\tm.exe demo gabrieldemarmiesse/python-on-whales --from 2023-01-01 --to 2023-07-01 --llm dry-run --predictors random,kb_heuristic,kb_bugs --html data/demo_canli.html
```
**On screen:** one block per date. Point at a flagged commit marked `BUG, fixed 2023-05-25 (+84 d)`: the tool warned in March, the real fix came in May.
At the end, 7 attempts to look at the future, all `blocked`.
> "At every date the tool knows only the past. Here we tried to cheat in seven ways on purpose, and all of them were blocked."

Do not use this table to compare methods: it holds very few bugs.

### Step 2. What did not work, and why (2 min, show the table in section 1)
> "First we gave Claude the history as extra reading. It did not help. We looked for the reason: 92% of what a fix needs is already in the code. So we
> asked a different question, one that only history can answer."

### Step 3. Which commit caused this bug? Live (2 min, runs 3 s)
```powershell
.venv\Scripts\python -m timemachine.culprit find data/yt-dlp__yt-dlp "[Version 2023.01.02] /etc/yt-dlp.conf is not loaded" --at 2023-01-05
```
**On screen:** five commits. The first one, `8e40b9d1ec Improve plugin architecture`, is the real culprit.

Then one that it misses, to be honest about the limits:
```powershell
.venv\Scripts\python -m timemachine.culprit find data/qutebrowser__qutebrowser "AttributeError when right-clicking download bar" --at 2021-01-29
```
The real culprit, `68b81511e`, is not among the five.
> "It is right in about half of the cases. On 115 real reports the right commit is in the top 5 for 56%, against 43% for the best git search we tried.
> No LLM, no cost, three seconds."

The model behind this command has also learned from these reports. The evidence is the table of 115 reports, not this example.

### Step 4. Finding risky commits (1 min, runs 37 s: start it before you talk)
```powershell
.venv\Scripts\python -m timemachine.learnbugs data/django__django:2020-01-01:2025-07-01 data/gentoo__portage:2011-01-01:2025-12-01 data/mesonbuild__meson:2018-01-01:2025-12-01 data/yt-dlp__yt-dlp:2021-01-01:2025-12-01 data/qutebrowser__qutebrowser:2014-01-01:2025-12-01
```
**On screen:** the block `all: 879 bugs`, with size 393, `kb_heuristic` 349 and `kb_bugs` 449.
> "Every project is scored by a model that never saw it."

### Step 5. Cost against a plain LLM (2 min, show section 3)
> "We paid for the same 4,356 commits twice: once the plain way and once our way. Ours was 6.3 times cheaper and we could not measure a loss in quality."

Optional, 29 s, shows that saved answers cost nothing (`total $0.000`):
```powershell
.venv\Scripts\python -m timemachine.culprit_llm data/qutebrowser__qutebrowser --weights runs/culprit/result.json --arms list,git20,kb20
```
This is only qutebrowser, 14 reports, where the knowledge base looks best. For the real result show `runs/culprit/recount.txt`.

### Step 6. Limits and next steps (1 min)
> "Almost half of the bugs are still missed, and a Claude that searches git itself is as good as ours. Next we will give Claude the knowledge base as a
> search tool and see whether it beats git alone."

### Spare: Claude's patches next to the real fixes (opens at once)
```powershell
start data\gabrieldemarmiesse__python-on-whales\nextchange_report_haiku.html
```

### Before the demo
- Run every command once. The `data/` folder is not in git, so the demo must run on this computer.
- Keep `docs/FINDINGS_AND_DEMO.md` open for the tables, in case a command fails.

## 5. Questions that may come

- **"So is the knowledge base useless?"** We could not show a benefit for writing fixes. For finding the source of a bug it is clearly the best of the
  methods without an LLM.
- **"Claude can already search git. Why do you need this?"** A fair question. In the top 5 they are tied. Ours is free, takes seconds, and no code leaves the computer.
- **"Can we trust the results?"** The learning methods were tested on projects they had never seen, and for the culprit search the success rule was
  written down first. Still, almost half of the bugs are missed.
- **"Could the model remember these bugs?"** Haiku could, because the projects are public. The results without an LLM are not affected.
