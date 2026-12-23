"""kb_bugs: facts of a change, cross-project learning, and the predictor inside the sandbox."""
import random

from conftest import ts
from timemachine.evaluate import replay, replay_incremental
from timemachine.gitutil import run_git
from timemachine.heuristics import WEIGHTS, KBBugs
from timemachine.kb.change_facts import change_facts
from timemachine.learnbugs import commit_facts, fit

DIFF = """diff --git a/src/a.py b/src/a.py
new file mode 100644
--- /dev/null
+++ b/src/a.py
@@ -0,0 +1,6 @@
+def f(x):
+    # a comment
+    if x is None:
+        return None
 context
+    raise ValueError
-old = 1
diff --git a/tests/test_a.py b/tests/test_a.py
--- a/tests/test_a.py
+++ b/tests/test_a.py
@@ -1 +1,2 @@
+assert f(1)
diff --git a/README.md b/README.md
--- a/README.md
+++ b/README.md
@@ -1 +1 @@
+docs
"""


def test_change_facts():
    f = change_facts("Added support for x\n\nbody", DIFF)
    assert (f["added"], f["deleted"], f["code_files"], f["hunks"]) == (4, 1, 1, 2)      # the comment is not code
    assert (f["branches"], f["returns"], f["exceptions"], f["nones"], f["defs_added"]) == (1, 1, 1, 2, 1)
    assert (f["test_lines"], f["no_tests"], f["doc_lines"], f["new_file"]) == (1, 0.0, 1, 1.0)
    assert f["says_added"] == 1.0 and f["says_cleanup"] == 0.0
    assert change_facts("", "")["added"] == 0
    assert set(WEIGHTS) == set(f) | {"lines", "size_curve"}                  # the stored weights match the facts


def test_fit_finds_the_fact_that_holds_everywhere():
    rng, rows = random.Random(0), []
    for repo in "ab":
        for month in range(40):
            facts = {}
            for i in range(10):
                facts[i] = {"lines": rng.randint(1, 100), "signal": float(i == 0), "noise": rng.random()}
            for i, r in KBBugs.ranks(facts).items():
                rows.append({"repo": repo, "group": f"{repo}{month}", "bug": i == 0, "ranks": r})
    w = fit(rows, l2=1.0)
    assert w["signal"] > 1 and abs(w["noise"]) < 0.5 * w["signal"]


def test_training_and_sandbox_see_the_same_facts(history):
    db, repo = history
    from timemachine.view import TimeView
    shas = run_git(repo, "rev-list", "HEAD").split()
    got = commit_facts((repo, shas))
    view = TimeView(db, repo, ts("2021-06-01"))
    msg = {c["sha"]: c["message"] for c in view.commits()}
    assert set(got) == set(shas)
    assert all(got[s] == change_facts(msg[s].strip(), view.diff(s)) for s in shas)


def test_kb_bugs_is_the_same_in_the_sandbox(history):
    db, repo = history
    times = [ts("2020-05-01"), ts("2020-08-01")]
    want = replay(db, repo, KBBugs(), times, lookback_days=60)["output1_risky_change"]
    assert replay_incremental(db, repo, ["kb_bugs"], times, lookback_days=60)["results"][0]["output1_risky_change"] == want
