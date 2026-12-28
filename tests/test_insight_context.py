"""--context full-diff, bug-pairs: more evidence per commit, never from after T."""
import pytest
from conftest import ts
from timemachine.insight import ClaudeInsight, blamed_hunks, cut, diff_of
from timemachine.sandbox.host import SandboxHost


class Recorder:
    def __init__(self):
        self.requests = []

    def call(self, req):
        self.requests.append(req)
        return {"text": None, "dry_run": True}


def prompts(history, tmp_path, at, **options):
    db, repo = history
    llm = Recorder()
    with SandboxHost(db, repo, "claude_insight", options=options, llm=llm, root=str(tmp_path / "box")) as h:
        h.advance(ts(at))
        since = ts(at) - 90 * 86400
        h.risky([r["row"][0] for r in _commits(db, since, ts(at))])
    return llm.requests


def _commits(db, t0, t1):
    from timemachine.store import connect
    return [{"row": list(r)} for r in connect(db).execute("SELECT sha FROM commits WHERE ts>=? AND ts<=?", (t0, t1))]


def test_default_prompt_has_neither(history, tmp_path):
    reqs = prompts(history, tmp_path, "2020-08-01")
    assert len(reqs) == 1
    assert "EARLIER BUGS" not in reqs[0]["user"] and "diff --git" not in reqs[0]["user"]


def test_full_diff_and_bug_pairs_reach_the_prompt_from_the_past_only(history, tmp_path):
    user = "".join(r["user"] for r in prompts(history, tmp_path, "2020-08-01", full_diff=True, bug_pairs=True))
    assert "diff --git" in user
    assert "EARLIER BUGS IN THESE FILES" in user and "introduced by:" in user and "fixed by:" in user
    assert "Fix crash in feature 5" in user            # July fix
    assert "Fix crash in feature 7" not in user        # September, after T
    assert "Add feature 9" not in user


def test_requests_are_split_at_the_size_cap(history, tmp_path):
    reqs = prompts(history, tmp_path, "2020-08-01", full_diff=True, max_request_chars=1500)
    assert len(reqs) > 1


def test_cut_and_diff_of():
    assert cut("a\nbb\ncc\n", 100) == "a\nbb\ncc\n"
    assert cut("aaaa\nbbbb\ncccc", 7).startswith("aaaa\n… cut:")
    d = "diff --git a/x.py b/x.py\n+1\ndiff --git a/y.py b/y.py\n+2"
    assert diff_of(d, {"y.py"}) == "diff --git a/y.py b/y.py\n+2"


def test_introducing_diff_keeps_only_the_hunks_the_fix_changed():
    cause = "diff --git a/x.py b/x.py\n@@ -1 +1 @@\n+unrelated_thing = 1\n@@ -50 +50 @@\n+timeout = read(config)"
    fix = "diff --git a/x.py b/x.py\n@@ -50 +50 @@\n-timeout = read(config)\n+timeout = read(config) or 10"
    got = blamed_hunks(cause, fix)
    assert "timeout = read(config)" in got and "unrelated_thing" not in got and got.startswith("diff --git")
    assert blamed_hunks(cause, "diff --git a/x.py b/x.py\n@@ -1 +1 @@\n+new") == cause


def test_bug_pairs_work_together_with_evidence_and_structured_answers(history, tmp_path):
    reqs = prompts(history, tmp_path, "2020-08-01", bug_pairs=True, evidence=True, structured=True, whole_functions=True)
    assert "EARLIER BUGS IN THESE FILES" in reqs[0]["user"] and "defect (integer" in reqs[0]["system"]
    assert "Fix crash in feature 7" not in "".join(r["user"] for r in reqs)       # after T


def test_full_diff_and_whole_functions_exclude_each_other():
    with pytest.raises(ValueError):
        ClaudeInsight(full_diff=True, whole_functions=True)
