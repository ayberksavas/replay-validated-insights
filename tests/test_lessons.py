"""The Writer's LLM agent: which fixes it reads, what it sees, what it keeps, and how the lessons reach the prompt (fake client)."""
import json
import re
from types import SimpleNamespace

import pytest
from test_nextchange import app, FakeClaude, START, END      # noqa: F401 - app is a fixture
from timemachine.kb import KnowledgeBase
from timemachine.kbcompare import compare_knowledge, estimate_cost, lessons_verdict, render
from timemachine.llm import LLMGateway
from timemachine.nextchange import mine_tasks
from timemachine.sandbox.host import SandboxError, SandboxHost
from timemachine.system.lessons import LessonWriter, invented_names

GOOD = {"useful": True, "root_cause": "`parse` assumed text.", "rule": "`parse` must accept an empty string.",
        "fix_pattern": "A guard at the top of `parse`.", "applies_when": "crash on empty input"}
DIFF = "diff --git a/parser.py b/parser.py\n--- a/parser.py\n+++ b/parser.py\n@@ -1 +1,2 @@\n def parse(text):\n+    if not text: return ''\n" \
       "diff --git a/tests/test_p.py b/tests/test_p.py\n--- a/tests/test_p.py\n+++ b/tests/test_p.py\n@@ -1 +1 @@\n+secret_test = 1\n"


class View:
    def __init__(self, *answers, comments=()):
        self.answers, self.requests, self._comments = list(answers), [], comments

    def diff(self, sha):
        return DIFF.replace("parser.py", "start.py") if sha.startswith("b") else DIFF

    def file_at(self, sha, path):
        return "class Reader:\n    def parse(text): ..."

    def comments(self, n):
        return self._comments

    def llm(self, **req):
        self.requests.append(req)
        a = self.answers.pop(0) if self.answers else GOOD
        return a if "text" in a else {"text": json.dumps(a)}


def make_kb():
    kb = KnowledgeBase()
    issue = lambda n, title, body="", pr=0: {"kind": "issue", "vts": n, "row": (n, pr, n, "u", title, body)}
    commit = lambda c, ts, msg, *paths: {"kind": "commit", "vts": ts, "row": (c * 40, ts, ts, "ann", msg, ""), "files": [(p, 1, 1, int("test" in p), 0) for p in paths]}
    kb.apply([issue(1, "Parser crashes"), issue(2, "Improve things", "Closes #3", 1), issue(3, "Slow start"),
              commit("a", 30, "Fix parser, fixes #1", "parser.py", "tests/test_p.py"), commit("b", 40, "Improve (#2)", "start.py"),
              commit("c", 50, "Add a feature", "new.py"), commit("d", 60, "Fix tests", "tests/test_p.py"),
              commit("e", 70, "Fix style", *[f"m{i}.py" for i in range(30)])])
    return kb


def test_reads_each_fix_once_and_only_what_was_known_then():
    kb, w = make_kb(), LessonWriter()
    view = View(comments=[{"ts": 20, "body": "seen before"}, {"ts": 99, "body": "written after the fix"}])
    assert w.step(view, kb) == 2 and w.step(view, kb) == 0 and len(view.requests) == 2       # a: message, b: its PR closes #3
    first = view.requests[0]["user"]
    assert "Parser crashes" in first and "seen before" in first and "written after" not in first and "secret_test" not in first
    assert w.lessons["b" * 40]["numbers"] == [2, 3] and w.lessons["b" * 40]["title"] == "Slow start"


def test_a_missing_answer_is_asked_again_but_a_bad_one_is_not():
    kb, w = make_kb(), LessonWriter()
    view = View({"text": None, "skipped": "cost cap"}, {"text": "not json"})
    assert w.step(view, kb) == 0 and w.missing == {"a" * 40} and w.stats["unreadable"] == 1
    assert w.step(view, kb) == 1 and not w.missing and set(w.lessons) == {"a" * 40}


def test_useless_and_invented_lessons_are_dropped():
    kb, w = make_kb(), LessonWriter()
    assert w.step(View({**GOOD, "useful": False}, {**GOOD, "rule": "Call `normalize_everything()` first."}), kb) == 0
    assert LessonWriter().step(View({**GOOD, "rule": "`Reader.parse` takes `str`."}), kb) == 2      # not in the diff, but in the file
    assert w.stats["nothing_to_learn"] == w.stats["rejected_invented_names"] == 1
    assert invented_names(GOOD, DIFF) == [] and invented_names({**GOOD, "rule": "`parse.other`"}, DIFF) == ["parse.other"]


class Claude(FakeClaude):
    def create(self, **kw):
        if "useful" not in kw["output_config"]["format"]["schema"]["properties"]:
            return super().create(**kw)
        self.calls.append(kw)
        usage = SimpleNamespace(input_tokens=300, output_tokens=80, cache_creation_input_tokens=0, cache_read_input_tokens=0)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=json.dumps(GOOD))], stop_reason="end_turn", usage=usage)


LESSON_ARMS = ("none", "lessons", "lessons-shuffled")


def test_lessons_reach_the_later_task_only(app):
    db, repo = app
    fake = Claude()
    res = compare_knowledge(db, repo, START, END, arms=LESSON_ARMS, kinds=("issue", "pr"), llm=LLMGateway(client=fake))
    asked = [c["messages"][0]["content"] for c in fake.calls]
    assert sum(u.startswith("FIX COMMIT:") for u in asked) == 1                # the fix of #1, read once it had landed
    picks = [u for u in asked if "CANDIDATE FILES:" in u]
    issue1, pr3 = [u for u in picks if "TASK (issue #1)" in u], [u for u in picks if "TASK (pr #3)" in u]
    assert not any("PROJECT KNOWLEDGE" in u for u in issue1)
    assert any(re.search(r"PROJECT KNOWLEDGE.*rule: `parse` must accept", u, re.S) for u in pr3)
    s = res["summary"]
    assert s["tasks_answered_by_all"] == 2 and res["run"]["audit"]["high"] == 0 and "Lessons:" in s["lessons_verdict"]
    assert res["run"]["usage_by_arm"]["writer"]["api_calls"] == 1 and "1 fixes read, 1 lessons kept" in render(res)


def test_half_written_lessons_do_not_count_as_an_answer(app):
    db, repo = app

    class Broken(Claude):
        def create(self, **kw):
            if "useful" in kw["output_config"]["format"]["schema"]["properties"]:
                raise RuntimeError("overloaded")
            return super().create(**kw)

    res = compare_knowledge(db, repo, START, END, arms=LESSON_ARMS, kinds=("issue", "pr"), llm=LLMGateway(client=Broken()))
    assert res["tasks"][0]["answered"]["lessons"] and not res["tasks"][1]["answered"]["lessons"] and res["tasks"][1]["answered"]["none"]


def test_wiki_with_lessons_passes_the_self_check_and_keeps_the_wiki_search_unchanged(app):
    db, repo = app
    t = mine_tasks(db, repo, START, END, ("pr",))[-1]
    sections = {}
    for on in (False, True):
        with SandboxHost(db, repo, "claude_insight", llm=LLMGateway(client=Claude()), system={"lessons": on}) as h:
            out = h.advance(t["T"], snapshot=True)
            assert out["system"]["writer"]["check"]["ok"]
            pages = h._call({"op": "wiki"})
            assert any(p.startswith("lessons/") for p in pages) == on and ("latest lessons" in pages["index.md"]) == on
            sections[on] = h.predict_change(t, 3, knowledge="wiki")["info"]["sections"]
            if not on:
                with pytest.raises(SandboxError, match="lessons=True"):
                    h.predict_change(t, 3, knowledge="lessons")
    assert sections[True] == sections[False]


def test_dry_run_estimates_the_cost_and_calls_nobody(app):
    db, repo = app
    llm = LLMGateway(model="claude-haiku-5-5", mode="dry-run")
    res = compare_knowledge(db, repo, START, END, arms=LESSON_ARMS, kinds=("issue", "pr"), llm=llm)
    e = res["run"]["estimate"]
    assert e["calls"] == {"lesson": 1, "localize": 6, "ask": 0, "patch": 6, "code asked for": 0, "patch_retry": 0} and 0 < e["total_usd"] < 0.05
    assert "estimated live cost" in render(res) and llm.calls["api_calls"] == 0
    assert estimate_cost(LLMGateway(client=Claude()), 0) is None


def test_lessons_verdict():
    says = lambda none, fake: lessons_verdict({"lessons vs none": {"patch_f1": {"ci95": none}}, "lessons vs lessons-shuffled": {"patch_f1": {"ci95": fake}}})
    assert says([0.1, 0.2], [0.1, 0.2]).startswith("The lessons help")
    assert "not shown to beat" in says([0.1, 0.2], [-0.1, 0.1]) and "hurt" in says([-0.2, -0.1], [-0.1, 0.1])
