"""The last check before a prompt leaves the machine: anything from after T is refused and logged."""
import json
import os
import tempfile
from types import SimpleNamespace

from conftest import ts
from timemachine.kb.events import events_from_db
from timemachine.leakguard import LeakGuard
from timemachine.llm import LLMGateway
from timemachine.sandbox.host import SandboxHost
from timemachine.store import connect

T = ts("2020-06-30T00:00:00Z")


def _future_and_past(db):
    c = connect(db)
    fut = c.execute("SELECT sha, message FROM commits WHERE ts>? AND length(message)>=25 ORDER BY ts", (T,)).fetchone()
    past = c.execute("SELECT sha, message FROM commits WHERE ts<=? ORDER BY ts DESC", (T,)).fetchone()
    return fut, past, c


def test_guard_flags_future_hashes_subjects_and_issue_titles(history):
    db, _ = history
    fut, past, c = _future_and_past(db)
    g = LeakGuard(events_from_db(c))
    clean = g.scan(f"c1 | {past[1].splitlines()[0]}\ncommit {past[0][:12]}", T)
    assert clean["blocking"] == []
    assert g.scan(f"see {fut[0][:12]}", T)["blocking"] == [f"future commit hash {fut[0][:12]}"]
    assert any("future commit/issue text" in h for h in g.scan(f"c1 | {fut[1].splitlines()[0]}", T)["blocking"])
    title = c.execute("SELECT title FROM issues WHERE ts>? AND length(title)>=25", (T,)).fetchone()[0]
    assert g.scan(f"similar to: {title}", T)["blocking"]
    # the same texts are fine once they are in the past
    assert g.scan(f"c1 | {fut[1].splitlines()[0]}", ts("2021-06-01T00:00:00Z"))["blocking"] == []


class Fake:
    def __init__(self):
        self.calls = 0
        self.beta = SimpleNamespace(messages=self)
        self.messages = self

    def create(self, **kw):
        self.calls += 1
        u = SimpleNamespace(input_tokens=1, output_tokens=1, cache_creation_input_tokens=0, cache_read_input_tokens=0)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text="{}")], stop_reason="end_turn", usage=u)


def test_host_refuses_and_logs_a_leaking_prompt(history):
    db, repo = history
    fut, past, _ = _future_and_past(db)
    fake = Fake()
    log = os.path.join(tempfile.mkdtemp(), "prompts.jsonl")
    with SandboxHost(db, repo, "kb_heuristic", llm=LLMGateway(model="claude-haiku-5-5", client=fake, mode="live"),
                     prompt_log=log) as h:
        h.advance(T)
        req = {"system": "s", "schema": {"type": "object"}, "tag": "t"}
        bad = h._serve({"rpc": "llm", "request": {**req, "user": f"c1 | {fut[1].splitlines()[0]}"}})
        ok = h._serve({"rpc": "llm", "request": {**req, "user": f"c1 | {past[1].splitlines()[0]}"}})
        assert bad["result"]["skipped"] == "leak_guard" and h.stats["llm_blocked_leak"] == 1
        assert "skipped" not in ok["result"]
    assert fake.calls == 1                                    # the leaking prompt never reached the model
    entries = [json.loads(l) for l in open(log, encoding="utf-8")]
    assert len(entries) == 2 and entries[0]["T"] == T and entries[0]["leak_check"]["blocking"]
    assert entries[1]["leak_check"]["blocking"] == []


def test_the_issue_being_asked_about_is_not_a_leak(history):
    """Output 3 asks one second before the issue opens, so its own title is 'after T' by that second.
    The host hands that title over itself: it must reach the model. Anything else from after T must not."""
    db, repo = history
    c = connect(db)
    iss = c.execute("SELECT number, ts, title, body FROM issues WHERE is_pr=0 AND number=5").fetchone()
    fut = c.execute("SELECT message FROM commits WHERE ts>? AND length(message)>=25 ORDER BY ts", (iss["ts"],)).fetchone()
    q = {"number": iss["number"], "title": iss["title"], "body": "also with an empty config file"}   # matches #1 too
    fake = Fake()
    with SandboxHost(db, repo, "claude_insight", llm=LLMGateway(model="claude-haiku-5-5", client=fake, mode="live"),
                     options={"gate_ratio": 1e9}) as h:      # never skip the model because BM25 is sure
        h.advance(iss["ts"] - 1)
        h.similar(q, 5)
        assert fake.calls == 1 and h.stats["llm_blocked_leak"] == 0
        h.similar({**q, "body": q["body"] + " " + fut[0].splitlines()[0]}, 5)   # later commit subject smuggled in with the issue
        assert fake.calls == 1 and h.stats["llm_blocked_leak"] == 1
        # the pass ends with the question: the same title in any other prompt is still refused
        r = h._serve({"rpc": "llm", "request": {"system": "s", "user": f"c1 | {iss['title']}", "tag": "t"}})
        assert r["result"]["skipped"] == "leak_guard" and fake.calls == 1


def test_guard_is_not_mixed_up_between_histories():
    """Two histories in one process: each prompt is checked against its own (a list's id() can be reused)."""
    for i in range(50):
        sha = f"{i:02d}" + "ab" * 19
        events = [{"kind": "commit", "vts": T + 1, "row": [sha, T + 1, T + 1, "a", "msg", ""]}]
        assert LeakGuard.for_events(events).scan(f"see {sha}", T)["blocking"], f"history {i} checked against another one"
        del events


def test_a_later_title_that_quotes_released_code_is_not_a_leak(history, tmp_path):
    """A user pastes a line of code (an error message) into a later issue title: the code was there first."""
    import shutil
    import sqlite3
    db, repo = history
    db2 = str(tmp_path / "quoted.db")
    shutil.copyfile(db, db2)
    c = sqlite3.connect(db2)
    sha = c.execute("SELECT sha FROM commits WHERE ts<=? AND message LIKE 'Add feature%' ORDER BY ts DESC", (T,)).fetchone()[0]
    quoted = "diff --git a/src/core.py b/src/core.py"           # a line of every diff of src/core.py
    c.execute("INSERT INTO issues VALUES(?,?,?,?,?,?)", (99, 0, ts("2020-11-01T00:00:00Z"), "u", quoted, "x"))
    c.commit(); c.close()
    fake = Fake()
    with SandboxHost(db2, repo, "kb_heuristic", llm=LLMGateway(model="claude-haiku-5-5", client=fake, mode="live")) as h:
        h.advance(T)
        req = {"system": "s", "schema": {"type": "object"}, "tag": "t", "user": f"diff:\n{quoted}\n+ x = 1"}
        assert h._serve({"rpc": "llm", "request": req})["result"]["skipped"] == "leak_guard"   # nothing served yet
        h._serve({"rpc": "diff", "sha": sha})                       # the host serves that released diff
        assert "skipped" not in h._serve({"rpc": "llm", "request": req})["result"]
        assert h.stats["llm_blocked_leak"] == 1 and h.stats["llm_guard_code_quotes"] == 1
        later = {**req, "user": f"see {quoted} and {_future_and_past(db2)[0][1].splitlines()[0]}"}
        assert h._serve({"rpc": "llm", "request": later})["result"]["skipped"] == "leak_guard"   # real future text still stops it
    assert fake.calls == 1
