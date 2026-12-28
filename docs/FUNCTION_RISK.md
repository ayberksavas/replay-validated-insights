# Which changed function will need a fix?

Ranking whole commits by risk mostly measures commit size: a fix is traced to whoever wrote the lines it changes, so
big commits are blamed more often, and size alone beats the knowledge base on click and python-on-whales. This test asks
a narrower question, with size held still. No LLM, no cost:

    python -m timemachine.funcrisk data/pallets__click --from 2014-06-01 --to 2025-06-01

- **Unit:** one function changed by one commit in the last 30 days (Python, no tests or docs).
- **Labels**, from strict fixes (docs/GROUND_TRUTH.md) in the next 180 days. `wrote`: the fix changes a line this commit
  wrote in this function. `fixed`: the fix changes this function at all, also by only adding a missing check.
- **Methods:** a size model (changed lines, function length), size + recent activity, and size + activity + history (past
  fixes, fix share, time since the last fix, new or rewritten code, branches without tests, author). Each is refitted at
  every step on outcomes already closed.
- **Scores:** AUC over pairs from the same step, for any size and for pairs within 1.25x in both changed lines and
  function length (0.5 = coin flip), and the drop in log loss when facts are added (0 = no help). Intervals resample steps.

## Results (2026-12-23)
| | click, `wrote` | click, `fixed` | python-on-whales, `wrote` | python-on-whales, `fixed` |
| --- | --- | --- | --- | --- |
| labelled functions in scored steps | 43 | 166 | 16 | 28 |
| caught in the top 20%: size | 15 | 59 | 2 | 8 |
| caught in the top 20%: size + activity | 15 | 68 | 2 | 5 |
| caught in the top 20%: size + history | 15 | 58 | 3 | 6 |
| same-size AUC: size | 0.60 | 0.45 | 0.36 | 0.43 |
| same-size AUC: size + history | 0.66 | 0.46 | 0.41 | 0.59 |
| log-loss skill of history over size + activity | 0.00 [-0.10, 0.15] | 0.04 [-0.05, 0.14] | 0.05 [-0.14, 0.22] | -0.18 [-0.46, -0.03] |

- History does not reliably help. The one same-size gain (python-on-whales, `fixed`) rests on 28 labelled functions and
  its log loss gets worse once recent activity is in the model.
- What looks like bug history is partly attention: functions people are working on get fixed more.
- The test is small. It cannot rule out a modest effect; that needs several hundred bugs from more repositories.

## Not tried
Callers that were not updated after a signature change, and asking Claude for a concrete, checkable defect instead of a
risk score.
