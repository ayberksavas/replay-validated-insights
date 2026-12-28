"""Function-level bug test (funcrisk), strict labels, and next change from similar past work (kb_history)."""
import math
import os
import subprocess

import pytest
from conftest import ts
from test_nextchange import END, START, app  # noqa: F401 - the shared fixture repo
from timemachine.funcrisk import SIZE, auc, examples, owner, pairs, parse_u0, skill, spans, walk_forward
from timemachine.gitutil import run_git
from timemachine.groundtruth import DAY, Oracle
from timemachine.heuristics import KBHistory
from timemachine.ingest_git import ingest_git
from timemachine.nextchange import replay_next_change

V1 = "class Box:\n    def load(self, x):\n        a = x + 1\n        return a\n\n    def save(self, x):\n        return x\n"
V2 = V1.replace("a = x + 1", "a = x + 2").replace("return x\n", "y = x * 2\n        return y\n")
V3 = V2.replace("a = x + 2", "a = x + 3")                                   # changes the line V2 wrote in load
V4 = V3.replace("        y = x * 2\n", "        if x is None:\n            return 0\n        y = x * 2\n")   # only adds


@pytest.fixture(scope="module")
def boxes(tmp_path_factory):
    d = tmp_path_factory.mktemp("boxes")
    repo = str(d / "repo")
    os.makedirs(repo)

    def git(*a, date="2020-01-01T00:00:00Z"):
        env = {**os.environ, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
        subprocess.run(["git", "-C", repo, *a], check=True, env=env, capture_output=True)
    git("init", "-q", "-b", "main"); git("config", "user.email", "a@b.c"); git("config", "user.name", "a")
    git("config", "core.autocrlf", "false")
    for msg, date, body in (("Add boxes", "2020-01-01T10:00:00Z", V1), ("Change load and save", "2020-03-10T10:00:00Z", V2),
                            ("Fix load result", "2020-05-01T10:00:00Z", V3), ("Fix crash on empty save", "2020-05-20T10:00:00Z", V4),
                            ("Fix typo", "2020-05-21T10:00:00Z", V4 + "# note\n")):
        with open(os.path.join(repo, "box.py"), "w", newline="\n") as f:
            f.write(body)
        git("add", "."); git("commit", "-qm", msg, date=date)
    ingest_git(repo, str(d / "tm.db"))
    return str(d / "tm.db"), repo


def test_strict_labels_drop_typo_fixes(boxes):
    names = lambda labels: [r["message"].strip() for r in Oracle(*boxes, labels=labels).fix_commits(0, ts("2021-01-01"))]
    assert "Fix typo" in names("keyword")
    assert sorted(names("strict")) == ["Fix crash on empty save", "Fix load result"]
    with pytest.raises(ValueError):
        Oracle(*boxes, labels="nope")


def test_spans_and_diff_lines(boxes):
    sp = spans(V1)
    assert [n for *_, n in sp] == ["Box.load", "Box.save"]
    assert owner(sp, 3) == "Box.load" and owner(sp, 1) is None and spans("def broken(") == []
    assert parse_u0("diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1,2 @@ f\n-a\n+++b\n+c\n") == {"x.py": [(1, 1, 1, 2, ["++b", "c"])]}


def test_bug_is_placed_in_the_function_that_was_wrong(boxes):
    T = ts("2020-04-01")
    rows = {r["func"]: r for r in examples(Oracle(*boxes, labels="strict"), T, T)}
    assert set(rows) == {"Box.load", "Box.save"}
    assert rows["Box.load"]["wrote"] and rows["Box.load"]["fixed"]
    assert not rows["Box.save"]["wrote"] and rows["Box.save"]["fixed"]       # its fix only added lines
    assert rows["Box.load"]["func_changes"] == math.log1p(1) and rows["Box.load"]["func_fixes"] == 0   # nothing after T


def test_size_cannot_win_same_size_pairs():
    row = lambda T, y, lines, x: {"T": T, "path": "p", "func": f"{lines}{x}{y}", "wrote": y, "lines": math.log1p(lines),
                                  "length": math.log1p(20), "x": x}
    rows = [r for t in range(24) for r in (row(t * 30 * DAY, True, 50, 1.0), row(t * 30 * DAY, False, 5, 0.0),
                                           row(t * 30 * DAY, False, 50, 0.0))]
    size, full = walk_forward(rows, SIZE, "wrote"), walk_forward(rows, (*SIZE, "x"), "wrote")
    assert size[0] is None and size[-1] is not None                # nothing is scored before outcomes have closed
    assert auc(pairs(rows, size, "wrote"))["auc"] == 0.75 and auc(pairs(rows, size, "wrote", 1.25))["auc"] == 0.5
    assert auc(pairs(rows, full, "wrote", 1.25))["auc"] == 1.0
    assert skill(rows, size, full, "wrote")["skill"] > 0 and skill(rows, size, size, "wrote")["skill"] == 0


def test_kb_history_runs_in_the_sandbox_and_feeds_claude(app):  # noqa: F811
    db, repo = app
    seen = []
    res = replay_next_change(db, repo, ["kb_history", "claude_insight"], START, END, kinds=("issue", "pr"),
                             options={"claude_insight": {"change_history": True}}, on_task=lambda t, p, s, snap: seen.append(p))
    assert res["results"][0]["all"]["hit@3"] == 1.0
    assert len(seen) == 2 and all(p["claude_insight"]["files"] == p["kb_history"]["files"] for p in seen)   # no LLM: the shortlist


def test_kb_history_votes():
    from types import SimpleNamespace
    from timemachine.kb import KnowledgeBase
    kb = KnowledgeBase()
    commit = lambda i, msg, *files: {"kind": "commit", "row": (f"c{i}", i, i, "a", msg, ""), "files": [(f, 1, 0, 0, 0) for f in files]}
    kb.apply([commit(1, "Handle tar archives when copying", "copy.py"), commit(2, "Pretty colours", "style.py", "gone.py"),
              commit(3, "Rename everything about tar archives", *[f"f{i}.py" for i in range(30)])], as_of=9)
    view = SimpleNamespace(kb=kb, code=SimpleNamespace(exists=lambda p: p != "gone.py"))
    task = {"title": "copying tar archives fails", "body": "", "comments": []}
    assert set(KBHistory().votes(view, task)) == {"copy.py"}                 # the sweeping commit has no vote
    assert set(KBHistory().votes(view, {"title": "colours"})) == {"style.py"}      # deleted files are left out
