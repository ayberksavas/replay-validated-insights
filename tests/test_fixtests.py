"""Scoring patches with the real fix's tests. The last test needs Docker (skipped without it) and builds one image."""
import os
import subprocess

import pytest

from timemachine.fixtests import FixTests, check_tasks, ensure_images, judge_rows, parse_junit, render_tests, score_by_tests, solved
from timemachine.ingest_git import ingest_git
from timemachine.verify import docker_ok


def test_parse_junit():
    xml = """<testsuites><testsuite><testcase classname="t.a" name="ok"/><testcase classname="t.a" name="bad"><failure>x</failure></testcase>
    <testcase classname="t.a" name="skip"><skipped/></testcase><testcase classname="t.a" name="tear"/>
    <testcase classname="t.a" name="tear"><error>teardown</error></testcase></testsuite></testsuites>"""
    assert parse_junit(xml) == {"t.a::ok": "passed", "t.a::bad": "failed", "t.a::skip": "skipped", "t.a::tear": "failed"}
    assert parse_junit("") == {}


def test_solved_needs_every_test():
    r = {"new": "passed", "old": "passed"}
    assert solved(r, ["new"], ["old"])
    assert not solved({**r, "old": "failed"}, ["new"], ["old"])       # fixed it, but broke something else
    assert not solved({"old": "passed"}, ["new"], ["old"])            # a test that did not run did not pass
    assert not solved(r, [], ["old"])                                 # nothing to show


def test_patch_for_a_file_with_windows_line_endings(tmp_path, monkeypatch):
    import timemachine.fixtests as F
    seen = {}

    def docker(cmd, **kw):                  # stands in for the container: looks at the tree it was given
        if cmd[0] != "docker":
            return real(cmd, **kw)
        tree = next(x for x in cmd if x.endswith(":/src:ro"))[:-len(":/src:ro")]
        seen["code"] = open(os.path.join(tree, "a.py"), "rb").read()
        return subprocess.CompletedProcess(cmd, 0, "TM_EXIT=0\n" + F.MARK + "\n<testsuite/>", "")

    real = subprocess.run
    monkeypatch.setattr(F, "export_tree", lambda repo, sha, dest: open(os.path.join(dest, "a.py"), "wb").write(b"x = 1\r\ny = 2\r\n"))
    monkeypatch.setattr(F.subprocess, "run", docker)
    r = FixTests("", "").run("py312", "s", "s", "--- a/a.py\n+++ b/a.py\n@@ -2 +2 @@\n-y = 2\n+y = 3\n")
    assert "error" not in r and seen["code"] == b"x = 1\ny = 3\n"


class Fake:
    """`judge` accepts the patch "good"; task s2 has no usable tests."""
    def __init__(self):
        self.runs = []

    def check(self, t):
        ok = t["sha"] != "s2"
        return {"sha": t["sha"], "env": "py312" if ok else None, "why": "" if ok else "the real fix changed no tests"}

    def judge(self, check, patch):
        self.runs.append((check["sha"], patch))
        return {"solved": patch == "good", "why": "" if patch else "no patch", "broke": 0}


def row(sha, a, b, answered=True):
    return {"task": {"sha": sha, "number": 1}, "answered": {"none": True, "wiki": answered},
            "scores": {"none": {"patch_f1": 0.5}, "wiki": {"patch_f1": 0.2}}, "preds": {"none": {"patch": a}, "wiki": {"patch": b}}}


def test_summary_counts_only_tasks_that_can_be_judged_in_every_arm(tmp_path):
    ft = Fake()
    res = {"tasks": [row("s1", "bad", "good"), row("s2", "good", "good"), row("s3", "good", "good"), row("s4", None, "good", answered=False)],
           "run": {"arms": ["none", "wiki"]}, "summary": {}}
    s = score_by_tests(ft, res, str(tmp_path / "c.json"))
    assert (s["tasks"], s["runnable"], s["used"], s["solved"]) == (4, 3, 2, {"none": 1, "wiki": 2})
    assert s["pairs"]["wiki vs none"]["better"] == 1 and s["not_runnable"] == {"the real fix changed no tests": 1}
    assert ft.runs.count(("s3", "good")) == 1                         # the same patch in two arms runs once
    assert res["tasks"][1]["tests"] is None and "solved   2 of 2" in render_tests(s)
    ft.check = None                                                   # remembered: not checked again
    assert check_tasks(ft, [{"sha": "s1"}], str(tmp_path / "c.json"))["s1"]["env"] == "py312"


@pytest.mark.skipif(not docker_ok(), reason="needs Docker")
def test_real_containers(tmp_path):
    ensure_images(["py312"])
    d = tmp_path / "repo"

    def commit(msg, date, **files):
        for name, body in files.items():
            p = d / name.replace("__", "/").replace("_py", ".py")
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body)
        env = {**os.environ, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
        subprocess.run(["git", "-C", str(d), "add", "."], check=True)
        subprocess.run(["git", "-C", str(d), "-c", "user.email=a@b.c", "-c", "user.name=a", "commit", "-qm", msg], check=True, env=env)

    d.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(d)], check=True)
    old = "from calc import add, neg\n\ndef test_neg():\n    assert neg(1) == -1\n"
    code = "def add(a, b):\n    return a - b\n\ndef neg(a):\n    return -a\n"
    commit("Add calculator", "2021-01-05T10:00:00Z", src__calc_py=code, tests__test_calc_py=old)
    commit("Fix add", "2021-02-05T10:00:00Z", src__calc_py=code.replace("a - b", "a + b"),
           tests__test_calc_py=old + "\ndef test_add():\n    assert add(2, 3) == 5\n")
    ingest_git(str(d), str(tmp_path / "tm.db"))
    sha = subprocess.run(["git", "-C", str(d), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    ts = int(subprocess.run(["git", "-C", str(d), "show", "-s", "--format=%ct", sha], capture_output=True, text=True).stdout)
    ft = FixTests(str(tmp_path / "tm.db"), str(d))
    c = ft.check({"sha": sha, "ts": ts})
    assert c["env"] == "py312" and [t.split("::")[1] for t in c["must_fix"] + c["must_keep"]] == ["test_add", "test_neg"]
    patch = lambda new, line=2, was="    return a - b": f"--- a/src/calc.py\n+++ b/src/calc.py\n@@ -{line} +{line} @@\n-{was}\n+{new}\n"
    assert ft.judge(c, patch("    return sum((a, b))"))["solved"]                      # another way to write the fix
    assert not ft.judge(c, patch("    return a * b"))["solved"]
    both = patch("    return a + b") + "@@ -5 +5 @@\n-    return -a\n+    return a\n"
    got = ft.judge(c, both)
    assert not got["solved"] and got["fixed"] == 1 and got["broke"] == 1
    assert "does not apply" in ft.judge(c, patch("x", was="not there"))["why"]
    rows = [{"task": {"sha": sha}, "preds": {"none": {"patch": None}}}]
    judge_rows(ft, rows, ["none"], {sha: c})
    assert rows[0]["tests"]["none"] == {"solved": False, "why": "no patch"}
