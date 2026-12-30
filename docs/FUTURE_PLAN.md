# What can we try next?

30 December 2026. Results so far: `docs/FINDINGS_AND_DEMO.md`. Costs are for Haiku 5.5, estimated from the runs we have. Turkish version:
`docs/GELECEK_PLANI.md`.

## What we have learned so far
1. Adding history to Claude's prompt as text showed no benefit. Trying new kinds of text should not be a priority.
2. History helps with questions whose answer exists only in the history.
3. Past bugs are worth more as training data than as text.
4. Giving Claude tools (asking for code, searching git) gained more than giving it ready-made information.

## Order of priority

| # | Experiment | Why | Cost | When do we stop? |
|---|---|---|---|---|
| 1 | Give Claude the knowledge base as a **tool** | A Claude that searches git is our strongest rival | ~$0.3 | If it does not beat that Claude by 5 points in the top 5 |
| 2 | More real bug reports | 115 reports cannot prove a difference of 5-6 points | $0 | No stop rule: the other experiments need it |
| 3 | Claude tests its own patch | 3 of 23 failed patches only broke another test | ~$1 | If it does not solve at least 3 more of the same issues |
| 4 | Blind test of `kb_bugs` on new projects | The test so far was not fully blind | $0 | If it does not beat size |
| 5 | Ask Claude for a **provable bug** instead of a score | Haiku improved the order but found no more bugs | ~$1 | If fewer than half of its findings are confirmed |
| 6 | Three stages: free method, Haiku, large model | The 21x saving was found after seeing the result | ~$2-3 | If fewer bugs are caught |

### 1. The knowledge base as a tool
Today we give Claude a finished list. Instead, put a `knowledge_base(question)` tool next to the git search, and let Claude ask with the words it wants, as
often as it wants. Comparison: the same Claude, the same number of requests, only this tool differs. This should come first, because it answers "why a
knowledge base?".

### 2. More real reports
- To see a difference of 5-6 points with confidence we need roughly 500-600 reports.
- The bugs of Django and Gentoo (portage) are not on GitHub but on their own sites. Collecting them there is the fastest way to grow.
- On the way, find out why there is no gain on meson.

### 3. Test the patch before handing it in (also first on Ayberk's roadmap)
Claude runs its patch against the tests of that day, sees what broke, and corrects it. Running the tests needs a working Docker.
**Where the knowledge base fits:** choosing which tests to run first.

### 4. A blind test for `kb_bugs`
3-5 new projects whose developers name the commit at fault in their messages. Code and weights stay the same, and the plan is written first. Also look at why
it does badly on python-on-whales (25 of 67 bugs, size alone 32).

### 5. Proof instead of a score
Instead of "how risky is this commit?", ask "which line breaks, with which input, and how? Write a test." If the test passes on the old code and fails on the
new code, the bug is proven. This is expensive, so use it only on the 10-20% that `kb_bugs` picks.

### 6. Three stages
`kb_bugs` picks 30% (free), Haiku reads those, and a large model looks only at the top 5%. Test the shares on new months, written down beforehand.

## Other questions that only history can answer
- **Was this bug reported before?** The right answers exist on GitHub as "duplicate of". We have the code for this (Output 3), but not enough data.
- **Was this tried and reverted before?** Reverted commits are recorded in git.
- **What else should change together with this file?** Hide one file of a real commit and let the tool guess it.
- **Why is this code the way it is?** Very useful to people, but hard to score automatically.

## Lower the cost further
- **Batch API:** 50% off when the result is not needed at once. Good for a nightly scan. We do not use it yet.
- **Avoid long prompts:** with Haiku a request over 100,000 tokens costs 5 times as much. Our program counts this correctly but does not prevent it.
- **Packet size:** try 40 commits per request instead of 20, and measure that quality does not drop.

## What we should not do
- Try more forms of wiki, lessons or notes. Three different forms showed no benefit.
- Choose the measure after seeing the result. The measure and the stop rule come first (example: `runs/culprit/PLAN.txt`).
- Generalise from one project. The large gain on Django did not repeat on four new projects.
- Forget that the model may remember. In the next runs, report bugs from after its knowledge date (June 2026 for Haiku) separately.

## Suggested order
1. Week 1: collect more reports (2) and write the plan.
2. Week 2: make the knowledge base a tool (1) and test it once.
3. Week 3: blind test of `kb_bugs` (4) and testing the patch (3).
4. Week 4: 5 or 6, depending on the results.
