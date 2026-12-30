# Roadmap

**Goal:** show that Claude with our knowledge base (KB) does better than the same Claude without it. Results so far: `docs/STATE.md`.

## Next
1. **Let Claude run the project's existing tests on its patch** before it hands it in (the tests as of T, in the container). On click, 3 of the
   23 issues that `full` misses pass the real fix's tests but break another one. Use `full` (whole files, 11 of 34 solved) as the new baseline;
   the whole KB on top of it (`max`) solves 10. Also run both on python-on-whales (`docs/KB_COMPARE.md`).
2. **Make the KB add something on top of asking for code.** Letting Claude ask once for missing code works (18 of 51 judged issues solved
   instead of 13), KB v2 adds nothing measurable to it (`docs/KB_COMPARE.md`). Ideas, to be tuned on jwst only: leave the KB out of the
   file-picking request, and show past changes only for the function Claude is about to change. Use `ask` as the new baseline.
3. **More issues that tests can judge.** 51 of 110 today, so only a large effect is visible. Add repositories whose tests run
   without a network or a Docker engine.
4. **Bug finding with Claude on top of `kb_bugs`.** The earlier gain from the KB rests on 24 bugs, and Claude was only
   compared with `kb_heuristic`. Repeat on the projects with named bug labels (`docs/BUG_FINDING.md`).
5. **`kb_bugs` on new projects** whose developers name the culprit; it is worse than size on python-on-whales.

## Later
- Repositories or periods after the model's training cutoff.
- Edited issue text can leak later information (`docs/STATE.md`, known gaps).
- Outputs 4 (diff similarity to past bugs), 5, 6 and 7 of `PROJECT.pdf`.
- Insight notes: on mopidy-spotify the placebo notes scored the same as the real ones; decide whether to keep them.
