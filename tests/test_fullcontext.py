"""The arms without token savings (fullcontext.py): whole files, any number of requests, the KB only in `max`, nothing
from the future, and a dollar cap that knows the price of long prompts (fake client, no API calls)."""
import json
import re
from types import SimpleNamespace

import pytest
from test_kb2 import Code
from test_nextchange import app, FakeClaude, START, END, FIX_FIND, FIX_REPLACE      # noqa: F401 - app is a fixture
from timemachine.audit import whole_prompt
from timemachine.fullcontext import search, source_block, unparsable
from timemachine.kbcompare import compare_knowledge, max_verdict, render
from timemachine.llm import LLMGateway

ARMS = ("none", "full", "max")
EDIT = {"file": "src/app/parser.py", "find": FIX_FIND, "replace": FIX_REPLACE}


class Talks(FakeClaude):
    """Plays a script in every conversation: one answer per turn, the last one repeated."""

    def __init__(self, *script):
        super().__init__()
        self.script = script

    def create(self, **kw):
        messages = kw["messages"]
        if not isinstance(messages[0]["content"], list):
            return super().create(**kw)
        self.calls.append(kw)
        out = self.script[min(len(messages) // 2, len(self.script) - 1)]
        if isinstance(out, Exception):
            raise out
        text = out if isinstance(out, str) else json.dumps({"need": [], "edits": [], "summary": "s", **out})
        usage = SimpleNamespace(input_tokens=10, output_tokens=10, cache_creation_input_tokens=0, cache_read_input_tokens=0)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason="end_turn", usage=usage)

    def talks(self):
        return [c["messages"] for c in self.calls if isinstance(c["messages"][0]["content"], list)]


def run(app, *script, arms=ARMS, **kw):
    fake = Talks(*script)
    return compare_knowledge(*app, START, END, arms=arms, llm=LLMGateway(client=fake, **kw)), fake


def need(kind, what="", file=""):
    return {"kind": kind, "what": what, "file": file}


def test_same_files_in_both_arms_and_the_kb_only_in_max(app):
    res, fake = run(app, {"edits": [EDIT]})
    full, best = fake.talks()
    assert full[0]["content"][0] == best[0]["content"][0]                       # shared, so it is read from the prompt cache
    code = full[0]["content"][0]["text"]
    assert all(f"=== src/app/{f}.py ===" in code for f in ("parser", "cli", "util")) and "tests/test_parser.py" in code
    assert "PROJECT KNOWLEDGE" not in full[0]["content"][1]["text"] and "INDEX FACTS" in best[0]["content"][1]["text"]
    assert all(res["summary"]["arms"][a]["patch_f1"] == 1.0 for a in ARMS) and res["run"]["audit"]["high"] == 0
    assert "The whole KB" in render(res)


def test_it_may_ask_again_and_again(app):
    asks = [{"need": [need("search", "parse("), need("definition", "slugify")]}, {"need": [need("file", file="tests/test_parser.py")]},
            {"need": [need("history", "", "src/app/util.py"), need("issue", "2"), need("knowledge", "util"), need("issue", "1")]}]
    res, fake = run(app, *asks, {"edits": [EDIT]})
    full, best = [t for t in fake.talks() if len(t) == 7]
    said = lambda t, i: t[i]["content"][0]["text"]
    assert "def slugify" in said(full, 2) and "src/app/parser.py:" in said(full, 2) and "def test_parse" in said(full, 4)
    assert said(full, 6).count("(nothing found)") == 4                           # the KB kinds do not exist without the KB
    assert "slugify loses accents" in said(best, 6) and "def shout" in said(best, 6)
    assert "should return an empty string" not in said(best, 6)                  # the task's own issue is hidden
    assert all(FIX_REPLACE not in json.dumps(t[:6]) for t in (full, best))
    assert res["tasks"][0]["preds"]["max"]["turns"] == 4 and res["summary"]["arms"]["max"]["patch_f1"] == 1.0


def test_it_hears_that_edits_do_not_apply_or_parse(app):
    res, fake = run(app, {"edits": [{**EDIT, "find": "nowhere"}]}, {"edits": [{**EDIT, "replace": "def ((("}]}, {"edits": [EDIT]}, arms=("none", "full"))
    last = fake.talks()[-1]
    assert "find does not occur" in last[2]["content"][0]["text"] and "no longer parses" in last[4]["content"][0]["text"]
    assert last[1]["role"] == "assistant" and "nowhere" in last[1]["content"][0]["text"] and res["summary"]["arms"]["full"]["patch_f1"] == 1.0


def test_unreadable_answers_empty_answers_and_endless_asking_end(app):
    res, _ = run(app, "{cut off", arms=("none", "full"))
    assert res["tasks"][0]["answered"]["full"] and res["tasks"][0]["preds"]["full"]["turns"] == 6
    res, _ = run(app, {}, arms=("none", "full"))
    assert res["tasks"][0]["preds"]["full"]["turns"] == 2 and res["summary"]["arms"]["full"]["patched"] == 0
    res, _ = run(app, {"need": [need("search", "x")]}, arms=("none", "full"))
    assert res["tasks"][0]["preds"]["full"]["turns"] == 30


def test_an_error_in_the_middle_does_not_count(app):
    res, _ = run(app, {"need": [need("search", "x")]}, RuntimeError("overloaded"), arms=("none", "full"))
    assert res["tasks"][0]["answered"] == {"none": True, "full": False}


def test_a_rerun_uses_the_saved_answers(app, tmp_path):
    script, path = ({"need": [need("search", "parse(")]}, {"edits": [EDIT]}), str(tmp_path / "c.jsonl")
    first, _ = run(app, *script, cache_path=path)
    again, fake = run(app, *script, cache_path=path)
    assert not fake.calls and again["summary"]["arms"] == first["summary"]["arms"]


def test_dry_run_prices_the_conversation(app):
    llm = LLMGateway(model="claude-haiku-5-5", mode="dry-run")
    e = compare_knowledge(*app, START, END, arms=("full", "max"), llm=llm)["run"]["estimate"]
    assert e["calls"]["conversations"] == 2 and 0 < e["usd"]["conversations"] <= e["total_usd"]


def test_files_are_whole_and_the_rest_is_listed():
    code = Code(src__a="def a():\n    pass\n", src__b="def b():\n    pass\n" * 50, tests__test_a="x = 1\n")
    text, shown = source_block(code, ["src/a.py", "src/b.py"], limit=100)
    assert shown == ["src/a.py"] and "src/b.py (101 lines): b" in text and "tests/test_a.py" in text and text.endswith("    pass\n")
    assert source_block(code, ["src/b.py"], limit=1)[1] == ["src/b.py"]          # never nothing, never a part of a file
    assert search(code, "def a") == "src/a.py:1: def a():" and search(code, "x = 1", "src/") == "" and "49 more" in search(code, "def b", limit=1)
    assert unparsable(code, {"src/a.py": "def ("})[0].startswith("src/a.py no longer parses") and unparsable(code, {"src/a.py": "a = 1"}) == []


def test_the_leak_check_reads_the_whole_conversation():
    text = whole_prompt({"system": "s", "prefix": "files", "user": "task", "turns": [{"assistant": [], "user": "reply"}]})
    assert text == "s\nfiles\ntask\nreply"


def test_long_prompts_cost_more_and_count_for_the_cap():
    class Long(FakeClaude):
        def create(self, **kw):
            usage = SimpleNamespace(input_tokens=1000, output_tokens=1000, cache_creation_input_tokens=0, cache_read_input_tokens=100_000)
            return SimpleNamespace(content=[SimpleNamespace(type="text", text="{}")], stop_reason="end_turn", usage=usage)
    llm = LLMGateway(model="claude-haiku-5-5", client=Long(), max_cost_usd=0.009)
    ask = lambda u: llm.call({"system": "s", "user": u, "schema": {}})
    ask("a")
    assert llm.cost_usd() == pytest.approx((1000 * .5 + 1000 * 2.5 + 100_000 * .05) / 1e6) and llm.calls["long_prompts"] == 1
    assert ask("b")["text"] and ask("c").get("skipped") == "cost cap"


@pytest.mark.parametrize("ci,says", [([.1, .2], "helps"), ([-.2, -.1], "hurts"), ([-.1, .1], "no effect")])
def test_verdict(ci, says):
    assert says in max_verdict({"max vs full": {"patch_f1": {"ci95": ci}}}) and max_verdict({}) == ""
