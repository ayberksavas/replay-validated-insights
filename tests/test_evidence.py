"""Evidence packets: richer history for the reviewer, and none of it from after T."""
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile

import pytest
from conftest import ts
from timemachine.ingest_git import ingest_git
from timemachine.sandbox.host import SandboxHost
from timemachine.store import connect

T = ts("2020-03-25T00:00:00Z")
OPTS = {"evidence": True, "diff_context": True, "whole_functions": True, "diff_lines": 100, "per_file": 40,
        "review_all": True}                                         # what --evidence --review all sets


def _foo(tag, n=12):
    return "def foo(x):\n" + "".join(f"    v{i} = x + {i}  # {tag if i >= n - 3 else 'base'}\n" for i in range(n)) + "    return v0\n\n\n"


def _bar(tag):
    return "def bar(y):\n" + "".join(f"    w{i} = y * {i}  # {tag if i >= 9 else 'base'}\n" for i in range(12)) + "    return w0\n"


@pytest.fixture(scope="module")
def repo_with_history():
    d = tempfile.mkdtemp()

    def git(*a, date="2020-01-01T00:00:00Z"):
        env = {**os.environ, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
        subprocess.run(["git", "-C", d, *a], check=True, env=env, capture_output=True)

    git("init", "-q", "-b", "main"); git("config", "user.email", "a@b.c"); git("config", "user.name", "a")
    state = {"foo": "v1", "bar": "v1", "test": 0}

    def commit(msg, date, foo=None, bar=None, test=False):
        state["foo"], state["bar"] = foo or state["foo"], bar or state["bar"]
        os.makedirs(f"{d}/src", exist_ok=True); os.makedirs(f"{d}/tests", exist_ok=True)
        open(f"{d}/src/mod.py", "w").write(_foo(state["foo"]) + _bar(state["bar"]))
        if test:
            state["test"] += 1
            open(f"{d}/tests/test_mod.py", "w").write(f"def test_mod():\n    assert {state['test']}\n")
        git("add", "."); git("commit", "-qm", msg, date=date)

    commit("Add module", "2020-01-05T10:00:00Z", test=True)
    commit("Change foo", "2020-01-20T10:00:00Z", foo="v2", test=True)
    commit("Fix crash in foo", "2020-02-05T10:00:00Z", foo="v3", test=True)
    commit("Extend bar", "2020-02-20T10:00:00Z", bar="v2", test=True)
    commit("Rework foo logic (#7)", "2020-03-10T10:00:00Z", foo="v4")             # the commit under review: no test
    commit("Fix wrong result in foo", "2020-03-20T10:00:00Z", foo="v5")           # released before T, blames it
    commit("Fix foo again in the future", "2020-06-01T10:00:00Z", foo="v6", test=True)   # after T
    db = os.path.join(d, "..", f"ev{os.path.basename(d)}.db")
    ingest_git(d, db)
    c = connect(db)
    for n, is_pr, date, title, body in ((5, 0, "2020-03-01T00:00:00Z", "Foo returns wrong value for negatives", "x"),
                                        (7, 1, "2020-03-08T00:00:00Z", "Rework foo logic", "Rework foo. fixes #5"),
                                        (9, 0, "2020-05-01T00:00:00Z", "Future report about foo crashing", "later")):
        c.execute("INSERT INTO issues VALUES(?,?,?,?,?,?)", (n, is_pr, ts(date), "u", title, body))
    c.execute("INSERT INTO issue_events VALUES(5,?,?,?,?)", (ts("2020-03-02T00:00:00Z"), "labeled", "m", json.dumps({"label": "bug"})))
    for cid, date in ((1, "2020-03-09T00:00:00Z"), (2, "2020-03-09T01:00:00Z"), (3, "2020-03-15T00:00:00Z"), (4, "2020-07-01T00:00:00Z")):
        c.execute("INSERT INTO comments VALUES(?,?,?,?,?,?)", (cid, 7, ts(date), "m", f"comment {cid}", "review"))
    c.commit(); c.close()
    return db, d


def _cut_at(db, t):
    """A copy of the store that simply has no row after t: what the world looked like at t."""
    out = db + f".cut{t}.db"
    shutil.copyfile(db, out)
    c = sqlite3.connect(out)
    c.execute("DELETE FROM commits WHERE ts>?", (t,))
    c.execute("DELETE FROM commit_files WHERE sha NOT IN (SELECT sha FROM commits)")
    for table in ("issues", "issue_events", "comments"):
        c.execute(f"DELETE FROM {table} WHERE ts>?", (t,))
    c.commit(); c.close()
    return out


def _review_prompt(db, repo):
    cands = [r[0] for r in connect(db).execute("SELECT sha FROM commits WHERE ts>=? AND ts<=? ORDER BY ts, sha", (T - 30 * 86400, T))]
    with SandboxHost(db, repo, "claude_insight", options=OPTS) as h:
        h.advance(T)
        h.risky(cands)
        stats, audit = dict(h.stats), h.audit_dir
    prompts = [json.loads(l) for l in open(os.path.join(audit, "llm.jsonl"), encoding="utf-8")]
    return prompts, stats, h.audit_summary


def test_packet_carries_the_new_history(repo_with_history):
    db, repo = repo_with_history
    prompts, stats, audit = _review_prompt(db, repo)
    assert len(prompts) == 1 and "usually changed together" in prompts[0]["system"]
    packet = next(p for p in prompts[0]["user"].split("\n\n") if "Rework foo logic" in p.splitlines()[0])
    assert "functions changed (earlier commits/fixes on each, last 2 years): mod.py:foo 4c/2f" in packet
    assert 'earlier fix in foo (before it): "Fix crash in foo"\n    - v9 = x + 9 # v2' in packet     # with what it changed
    assert 'earlier fix in foo (after it): "Fix wrong result in foo"' in packet
    assert 'already traced: released fix "Fix wrong result in foo" changed lines this commit wrote' in packet
    # the module changed 5 other times (the later fix alone); the test moved with it in 4 of them
    assert "usually changed together, not in this commit: tests/test_mod.py (4 of 5)" in packet
    assert 'PR: 2 comments before merge; says: "Rework foo. fixes #5"' in packet
    assert 'reviewers said: "comment 1" / "comment 2"' in packet and "comment 3" not in packet   # 3 came after the merge
    assert 'addresses issue "Foo returns wrong value for negatives" [bug]' in packet
    diff = packet.split("diff:", 1)[1]
    assert "\n def foo(x):" in diff and "  v0 = x + 0  # base" in diff and "  return v0" in diff   # the whole function
    assert "def bar" not in diff                                    # and only the changed one
    assert stats.get("blocked_requests", 0) == 0 and stats.get("llm_blocked_leak", 0) == 0 and audit["high"] == 0


def test_evidence_never_sees_the_future(repo_with_history):
    db, repo = repo_with_history
    full, _, _ = _review_prompt(db, repo)
    cut, _, _ = _review_prompt(_cut_at(db, T), repo)
    assert [p["user"] for p in full] == [p["user"] for p in cut]   # byte for byte: later history changes nothing
    text = full[0]["user"]
    assert "Fix foo again in the future" not in text and "Future report" not in text and "comment 4" not in text


def test_function_aware_diff_names_methods_and_still_refuses_the_future(tmp_path):
    from timemachine.system.watcher import parse_diff
    d = str(tmp_path / "r")
    os.makedirs(d)

    def git(*a, date):
        env = {**os.environ, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
        subprocess.run(["git", "-C", d, *a], check=True, env=env, capture_output=True)

    git("init", "-q", "-b", "main", date="2020-01-01T00:00:00Z")
    git("config", "user.email", "a@b.c", date="2020-01-01T00:00:00Z"); git("config", "user.name", "a", date="2020-01-01T00:00:00Z")
    body = lambda tag, t2: ("class Runner:\n    def start(self):\n" + "".join(f"        a{i} = {i}\n" for i in range(8))
                            + "\n    def run(self, job):\n" + "".join(f"        b{i} = '{tag}'\n" for i in range(8))
                            + "\n    def stop(self):\n" + "".join(f"        c{i} = '{t2}'\n" for i in range(8)))
    for msg, date, tag, t2 in (("add runner", "2020-01-05T00:00:00Z", "v1", "v1"), ("change run", "2020-02-05T00:00:00Z", "v2", "v1"),
                               ("later change to stop", "2020-06-05T00:00:00Z", "v2", "v2")):
        open(f"{d}/runner.py", "w").write(body(tag, t2))
        git("add", ".", date=date); git("commit", "-qm", msg, date=date)
    db = str(tmp_path / "r.db")
    ingest_git(d, db)
    shas = {r[1]: r[0] for r in connect(db).execute("SELECT sha, message FROM commits")}
    with SandboxHost(db, d, "kb_heuristic") as h:
        h.advance(ts("2020-03-01T00:00:00Z"))
        got = h._serve({"rpc": "diff", "sha": shas["change run"], "funcs": True})
        assert parse_diff(got["result"])["runner.py"]["touched"] == {"run"}     # the method, not the class
        future = h._serve({"rpc": "diff", "sha": shas["later change to stop"], "funcs": True})
        assert "LeakageError" in future["error"]
    assert h.audit_summary["counts"].get("blocked_request") == 1
