"""Bug knowledge base and learned scorer: real bug records, similar-bug search, and nothing from after T."""
import json
import os
import shutil
import sqlite3
import subprocess

import pytest
from conftest import ts
from timemachine.evaluate import replay_incremental
from timemachine.gitutil import run_git, szz_introducers
from timemachine.groundtruth import DAY
from timemachine.ingest_git import ingest_git
from timemachine.kb import KnowledgeBase
from timemachine.kb.bugs import BugKB, bug_category
from timemachine.kb.bm25 import tokenize
from timemachine.sandbox.host import SandboxHost
from timemachine.store import connect
from timemachine.view import TimeView

PORT = ("def parse_port(spec):\n    host, port = spec.split(':')\n    return int(port)\n\n\n"
        "def other():\n    return 0\n")
PORT_FIXED = ("def parse_port(spec):\n    host, _, port = spec.partition(':')\n    return int(port or 80)\n\n\n"
              "def other():\n    return 0\n")
HOST = "def parse_host(spec):\n    host, port = spec.split(':')\n    return host.strip()\n"


class HostView:
    """In-process stand-in for the sandbox view: the KnowledgeBase at T plus the two host services BugKB uses."""

    def __init__(self, db, repo, t):
        self.v, self.repo, self.as_of = TimeView(db, repo, t), repo, t

    def diff(self, sha, funcs=False):
        attrs = os.path.join(self.repo, "..", "py.attrs")
        open(attrs, "w").write("*.py diff=python\n")
        return run_git(self.repo, "-c", f"core.attributesFile={attrs}", "show", "--format=", "-U0", "--no-color", sha)

    def introducers(self, sha):
        return sorted(szz_introducers(self.repo, sha))

    def comments(self, n):
        return self.v.comments(n)


@pytest.fixture(scope="module")
def ports(tmp_path_factory):
    d = str(tmp_path_factory.mktemp("ports") / "r")
    os.makedirs(d)

    def git(*a, date="2020-01-01T00:00:00Z"):
        env = {**os.environ, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
        subprocess.run(["git", "-C", d, *a], check=True, env=env, capture_output=True)

    git("init", "-q", "-b", "main"); git("config", "user.email", "a@b.c"); git("config", "user.name", "a")
    for msg, date, files in (("Add port parsing", "2020-01-05T00:00:00Z", {"src/net.py": PORT}),
                             ("Fix crash when spec has no port", "2020-02-05T00:00:00Z", {"src/net.py": PORT_FIXED}),
                             ("Add host parsing", "2020-03-05T00:00:00Z", {"src/hosts.py": HOST})):
        os.makedirs(os.path.dirname(f"{d}/{list(files)[0]}"), exist_ok=True)
        for p, body in files.items():
            open(f"{d}/{p}", "w").write(body)
        git("add", "-A", date=date); git("commit", "-qm", msg, date=date)
    db = d + ".db"
    ingest_git(d, db)
    return db, d


def test_bug_record_says_where_what_and_who(ports):
    db, repo = ports
    view = HostView(db, repo, ts("2020-03-10T00:00:00Z"))
    kb = KnowledgeBase(view.v)
    bugs = BugKB()
    bugs.update(view, kb)
    sha = {c["message"].split("\n")[0]: s for s, c in kb._commits.items()}
    b = bugs.bugs[sha["Fix crash when spec has no port"]]
    assert b["id"] == "b1" and b["category"] == "crash/exception" and b["paths"] == ["src/net.py"]
    assert b["funcs"] == [("src/net.py", "parse_port")]
    assert b["intro"] == [sha["Add port parsing"]] and b["intro_subjects"] == ["Add port parsing"]
    assert b["buggy"]["src/net.py:parse_port"][0] == "host, port = spec.split(':')"        # what was wrong
    assert b["fixed"]["src/net.py:parse_port"][0] == "host, _, port = spec.partition(':')"  # how it was fixed
    assert [x["fix"] for x in bugs.traced(sha["Add port parsing"])] == [b["fix"]]
    assert len(bugs.func_bugs("src/net.py", "parse_port")) == 1 and bugs.density("src/net.py") > 0
    assert bugs.author_rate("a", kb) == 1 / (3 + 5)


def test_similar_past_bug_is_found_for_a_new_diff(ports):
    db, repo = ports
    view = HostView(db, repo, ts("2020-03-10T00:00:00Z"))
    kb = KnowledgeBase(view.v)
    bugs = BugKB()
    bugs.update(view, kb)
    hits = bugs.similar(tokenize("parse_host host, port = spec.split(':') return host.strip()"), k=3)
    assert hits and hits[0][0]["id"] == "b1"                 # the same split(':') pattern broke before
    assert bugs.similar(tokenize("render template html colour"), k=3) == []


def test_only_released_fixes_are_known(ports):
    db, repo = ports
    view = HostView(db, repo, ts("2020-01-20T00:00:00Z"))   # before the fix
    bugs = BugKB()
    bugs.update(view, KnowledgeBase(view.v))
    assert bugs.bugs == {} and bugs.summary()["bugs"] == 0


def test_bug_category():
    assert bug_category("Fix crash on empty input") == "crash/exception"
    assert bug_category("Handle Windows paths") == "compatibility"
    assert bug_category("Correct the total") == "logic"


TIMES = list(range(ts("2020-02-01T00:00:00Z"), ts("2020-12-15T00:00:00Z"), 30 * DAY))
CUT = TIMES[-1]


def _cut_at(db, t, out):
    shutil.copyfile(db, out)
    c = sqlite3.connect(out)
    c.execute("DELETE FROM commits WHERE ts>?", (t,))
    c.execute("DELETE FROM commit_files WHERE sha NOT IN (SELECT sha FROM commits)")
    for table in ("issues", "issue_events", "comments"):
        c.execute(f"DELETE FROM {table} WHERE ts>?", (t,))
    c.commit(); c.close()
    return out


def test_learned_scorer_trains_and_never_sees_the_future(history, tmp_path):
    db, repo = history
    opts = {"kb_learned": {"window_days": 60, "min_pos": 2}}
    full = replay_incremental(db, repo, ["kb_learned"], TIMES, window_days=60, options=opts)
    cut = replay_incremental(_cut_at(db, CUT, str(tmp_path / "cut.db")), repo, ["kb_learned"], TIMES, window_days=60, options=opts)
    rank = lambda r: [(s["T"], s["by_predictor"]["kb_learned"]["ranking"]) for s in r["steps"] if s.get("by_predictor")]
    assert rank(full) == rank(cut)                                   # every step ranked alike without the future
    st = full["results"][0]["sandbox"]["predictor_stats"]
    assert st["fits"] >= 1 and st["steps_learned"] >= 1 and st["positives"] >= 2, st   # it really learned
    assert set(st["weights"]) >= {"lines", "func_bugs", "similar_bug", "traced"}
    assert st["bugkb"]["bugs"] > 0


def test_deep_claude_prompt_is_identical_without_the_future(history, tmp_path):
    db, repo = history
    opts = {"claude_insight": {"evidence": True, "diff_context": True, "whole_functions": True, "structured": True,
                               "scorer": "learned", "learn_window": 60, "learn_min_pos": 2, "review_all": True}}
    prompts = []
    for d, name in ((db, "full"), (_cut_at(db, CUT, str(tmp_path / "cut2.db")), "cut")):
        os.environ["TM_AUDIT_DIR"] = str(tmp_path / f"audit_{name}")
        try:
            replay_incremental(d, repo, ["claude_insight"], TIMES, window_days=60, options=opts)
        finally:
            del os.environ["TM_AUDIT_DIR"]
        rows = [json.loads(l) for f in sorted((tmp_path / f"audit_{name}").glob("*/llm.jsonl")) for l in open(f, encoding="utf-8")]
        prompts.append([(r["t"], r["user"]) for r in rows])
    assert prompts[0] == prompts[1] and prompts[0]
    assert any("Answer with these fields" in (json.loads(l).get("system") or "")
               for f in (tmp_path / "audit_full").glob("*/llm.jsonl") for l in open(f, encoding="utf-8"))
    assert any("bugs traced to these functions before" in u or "similar past bug" in u for _, u in prompts[0])


def test_a_fix_is_never_its_own_similar_bug(ports):
    db, repo = ports
    view = HostView(db, repo, ts("2020-03-10T00:00:00Z"))
    kb = KnowledgeBase(view.v)
    bugs = BugKB()
    bugs.update(view, kb)
    fix = next(s for s, c in kb._commits.items() if c["message"].startswith("Fix crash"))
    words = tokenize("parse_port host, port = spec.split(':') host, _, port = spec.partition(':') Fix crash")
    assert bugs.similar(words, k=3)[0][0]["fix"] == fix                  # without exclusion it matches itself
    assert all(b["fix"] != fix for b, _ in bugs.similar(words, k=3, exclude_intro=fix))
