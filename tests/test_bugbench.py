"""kb_change, named-culprit labels and the landing-time bug benchmark."""
import os
import subprocess

import pytest
from conftest import ts
from timemachine.bugbench import compare, score_at_landing
from timemachine.evaluate import replay, replay_incremental
from timemachine.groundtruth import NAMED_RE, Oracle
from timemachine.heuristics import KBChange, mean_ranks
from timemachine.ingest_git import ingest_git


@pytest.fixture(scope="module")
def named(tmp_path_factory):
    d = tmp_path_factory.mktemp("named")
    repo = str(d / "repo")
    os.makedirs(repo)

    def git(*a, date="2020-01-01T00:00:00Z"):
        env = {**os.environ, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
        return subprocess.run(["git", "-C", repo, *a], check=True, env=env, capture_output=True, text=True).stdout.strip()

    def commit(msg, date, n):
        with open(os.path.join(repo, "a.py"), "w", newline="\n") as f:
            f.write("".join(f"x{i} = 0\n" for i in range(n)))
        git("add", "."); git("commit", "-qm", msg, date=date)
        return git("rev-parse", "HEAD")
    git("init", "-q", "-b", "main"); git("config", "user.email", "a@b.c"); git("config", "user.name", "a")
    commit("Start", "2020-01-01T10:00:00Z", 2)
    bad = commit("Add many things", "2020-02-01T10:00:00Z", 30)
    commit("Small change", "2020-02-02T10:00:00Z", 31)
    commit(f"Handle empty input.\n\nRegression in {bad}.", "2020-02-05T10:00:00Z", 32)
    ingest_git(repo, str(d / "tm.db"))
    return str(d / "tm.db"), repo, bad


def test_named_labels_need_an_explicit_culprit(named):
    db, repo, bad = named
    o = Oracle(db, repo, labels="named")
    assert o.named_culprits(0, ts("2021-01-01")) == {bad: ts("2020-02-05T10:00:00Z")}
    assert o.named_culprits(0, ts("2020-02-04")) == {}                        # the fix has not landed yet
    assert set(o.buggy_commits(ts("2020-02-03"), 30)) == {bad}
    for s in ("Bug in abc1234def.", "Fixes: abc1234def (\"Add x\")", "bugfix for abc1234def", "Fix abc1234def for py3.6"):
        assert NAMED_RE.search(s).group(1) == "abc1234def", s
    for s in ("Follow up to abc1234def.", "Fixed in abc1234def.", "Fixes #1234567", "This reverts commit abc1234def."):
        assert not NAMED_RE.search(s), s


def test_kb_change_scores():
    f = lambda added, deleted, test=0, doc=0: {"added": added, "deleted": deleted, "is_test": test, "is_doc": doc}
    assert mean_ranks([5, 1, 5]) == [2 / 3, 1 / 6, 2 / 3]
    assert KBChange.facts([f(9, 0, doc=1)]) is None and KBChange.facts([]) is None
    facts = {"new": KBChange.facts([f(50, 0), f(20, 0, test=1)]), "rewrite": KBChange.facts([f(5, 45)]), "tiny": KBChange.facts([f(1, 1)])}
    s = KBChange.scores(facts)
    assert s["new"] > s["rewrite"] > s["tiny"]


def test_bench_scores_at_landing(named):
    db, repo, bad = named
    rows = score_at_landing(Oracle(db, repo, labels="named"), ts("2020-01-15"), ts("2020-03-01"))
    assert len(rows) == 3 and [r["sha"] for r in rows if r["bug"]] == [bad]
    res = compare(rows)
    assert res["kb_change"]["caught"] == res["kb_change"]["bugs"] == 1
    assert res["kb_change"]["against"]["kb_heuristic"]["any_size"]["gain"] == 0


def test_kb_change_is_the_same_in_the_sandbox(history):
    db, repo = history
    times = [ts("2020-05-01"), ts("2020-08-01")]
    want = replay(db, repo, KBChange(), times, lookback_days=60)["output1_risky_change"]
    assert replay_incremental(db, repo, ["kb_change"], times, lookback_days=60)["results"][0]["output1_risky_change"] == want
