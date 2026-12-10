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
