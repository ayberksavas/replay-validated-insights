# Roadmap

**Goal:** show that Claude with our knowledge base (KB) does better than the same Claude without it. Results so far: `docs/STATE.md`.

## Next
1. **Let Claude ask once for missing code** before it writes a patch (a file or a function), in every arm of `tm kbcompare`. In 29
   of the 37 judged issues it did not solve alone, it saw only a part of a right file (`docs/KB_COMPARE.md`). One arm gets the
   code only; another also gets what the KB knows about that code (past fixes, related files, lessons). Free dry run first.
2. **More issues that tests can judge.** 51 of 110 today, so only a large effect is visible. Add repositories whose tests run
   without a network or a Docker engine.
3. **Bug finding with Claude on top of `kb_bugs`.** The earlier gain from the KB rests on 24 bugs, and Claude was only
   compared with `kb_heuristic`. Repeat on the projects with named bug labels (`docs/BUG_FINDING.md`).
4. **`kb_bugs` on new projects** whose developers name the culprit; it is worse than size on python-on-whales.

## Later
- Repositories or periods after the model's training cutoff.
- Edited issue text can leak later information (`docs/STATE.md`, known gaps).
- Outputs 4 (diff similarity to past bugs), 5, 6 and 7 of `PROJECT.pdf`.
- Insight notes: on mopidy-spotify the placebo notes scored the same as the real ones; decide whether to keep them.
