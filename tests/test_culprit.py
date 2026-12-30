"""Finding the commit that caused a reported bug: facts, no future, learning, scoring."""
import json
import os
import shutil
import subprocess
from array import array

import pytest
from conftest import ts
from timemachine.culprit import Index, YEAR, _answer, learn, load, questions, rank
from timemachine.ingest_git import ingest_git


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    d = tmp_path_factory.mktemp("culprit") / "shop"
    repo = str(d / "repo")
    os.makedirs(repo)

    def git(*a, date="2020-01-01T00:00:00Z"):
        env = {**os.environ, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
        return subprocess.run(["git", "-C", repo, *a], check=True, env=env, capture_output=True, text=True).stdout.strip()

    def commit(msg, date, path, body):
        with open(os.path.join(repo, path), "w", newline="\n") as f:
            f.write(body)
        git("add", "."); git("commit", "-qm", msg, date=date)
        return git("rev-parse", "HEAD")
    git("init", "-q", "-b", "main"); git("config", "user.email", "a@b.c"); git("config", "user.name", "a")
    commit("Start", "2020-01-01T10:00:00Z", "basket.py", "def total(items):\n    return sum(items)\n")
    git("tag", "-a", "v1.0", "-m", "x", date="2020-01-02T10:00:00Z")
    bad = commit("Speed up basket totals", "2020-02-01T10:00:00Z", "basket.py", "def total(items):\n    return items[0] + sum(items[1:])\n")
    commit("Print receipts in colour", "2020-02-03T10:00:00Z", "receipt.py", "def receipt(x):\n    return colour(x)\n")
    git("tag", "-a", "v1.1", "-m", "x", date="2020-02-04T10:00:00Z")
    late = commit("Basket totals round prices", "2020-03-01T10:00:00Z", "basket.py", "def total(items):\n    return round(items[0] + sum(items[1:]))\n")
    fix = commit(f"Fix basket total crash on empty basket\n\nRegression in {bad}.", "2020-04-01T10:00:00Z", "basket.py",
                 "def total(items):\n    return round(sum(items))\n")
    ingest_git(repo, str(d / "tm.db"))
    report = {"fix": fix, "ts": ts("2020-04-01T10:00:00Z"), "issue_ts": ts("2020-02-20"), "culprits": [bad], "seen": False,
              "title": "Crash with an empty basket", "body": f"- [x] I read the rules\n\nVersion 1.1, total() raises IndexError in basket.py since {bad}"}
    with open(d / "culprit_reports.json", "w", encoding="utf-8") as f:
        json.dump([report], f)
    return str(d), bad, late, fix


def test_only_commits_before_the_report_are_candidates(project):
    path, bad, late, fix = project
    p = load(path)
    facts = p.facts("Crash with an empty basket", "", ts("2020-02-20"))
    assert p.at[bad] in facts and p.at[late] not in facts and p.at[fix] not in facts
    assert p.facts("x", "", ts("2019-01-01")) == {}
    assert p.at[bad] not in p.facts("x", "", ts("2020-02-01") + YEAR + 86400 * 2)


def test_facts_of_the_culprit(project):
    path, bad, *_ = project
    p = load(path)
    f = p.facts("Crash with an empty basket", "Version 1.1, basket.py", ts("2020-02-20"))[p.at[bad]]
    assert f["in_release"] == 1.0 and f["names_file"] == 1.0 and f["title_path"] == 1.0 and f["after_release"] == 0.0
    old = p.facts("Crash with an empty basket", "Version 1.0", ts("2020-02-20"))[p.at[bad]]
    assert old["in_release"] == 0.0 and old["after_release"] == 1.0          # not in the version the reporter runs


def test_a_commit_named_in_the_report_gives_nothing_away(project):
    path, bad, *_ = project
    p, now = load(path), ts("2020-02-20")
    assert p.facts("Crash", f"since {bad}", now) == p.facts("Crash", "since", now)


def test_questions_and_answers(project, tmp_path):
    import pickle
    path, bad, *_ = project
    p = load(path)
    qs = questions(path, p)
    assert [(q["kind"], q["culprits"], q["seen"]) for q in qs] == [("title", [bad], True), ("report", [bad], False)]
    file = str(tmp_path / "p.pkl")
    with open(file, "wb") as f:
        pickle.dump(p, f)
    got = _answer((file, qs))
    assert len(got) == 2 and all(rank(q, {"title_path": 1.0, "recent": 0.01}) <= 2 for q in got)


def test_a_report_closed_by_two_fixes_is_one_question(project, tmp_path):
    path, bad, late, _ = project
    with open(os.path.join(path, "culprit_reports.json"), encoding="utf-8") as f:
        first = json.load(f)[0]
    rows = [first, {**first, "fix": late, "culprits": [late], "seen": True}, {**first, "title": "Another report of the same second"}]
    shutil.copy(os.path.join(path, "tm.db"), tmp_path)
    with open(tmp_path / "culprit_reports.json", "w", encoding="utf-8") as f:
        json.dump(rows, f)
    qs = [q for q in questions(str(tmp_path), load(path)) if q["kind"] == "report"]
    assert [(q["culprits"], q["seen"]) for q in qs] == [(sorted([bad, late]), True), ([bad], False)]


def test_index_window():
    i = Index([["a", "b"], ["a"], ["c"], ["a", "c"]])
    assert set(i.search(["a"], 0, 4)) == {0, 1, 3} and set(i.search(["a"], 1, 3)) == {1}
    assert i.rare(["a", "b", "zzz"], 0, 4) == ["b", "a", "zzz"]


def test_learning_and_ties():
    qs = [{"repo": r, "kind": "title", "right": [n % 5], "facts": {
        "title_msg": array("f", [0.5] * 5), "recent": array("f", [0.5] * 5),
        "good": array("f", [float(i == n % 5) for i in range(5)])}} for r in "ab" for n in range(20)]
    w = learn(qs, ["title_msg", "good"], 1.0)
    assert w["good"] > 1 and rank(qs[0], w) == 1
    assert rank(qs[0], {"title_msg": 1.0}) == 5                  # everything ties: the worst place counts
