"""KB v2: noise and weak matches are left out, past changes come with their code, the placebo is unrelated and as long,
Claude can ask once for code (and only learns what exists at T), and the older arms' prompts stay as they were."""
import json
import re

import pytest
from test_nextchange import app, FakeClaude, START, END, FIX_FIND, FIX_REPLACE      # noqa: F401 - app is a fixture
from timemachine.kb import KnowledgeBase
from timemachine.kb import precedents as P
from timemachine.kb.lookup import definitions, find
from timemachine.kbcompare import compare_knowledge, estimate_cost, kb2_verdict, render
from timemachine.llm import LLMGateway

ARMS = ("none", "ask", "kb2", "kb2-shuffled")


def diff(path, func, old, new):
    return f"diff --git a/{path} b/{path}\nindex 1..2 100644\n--- a/{path}\n+++ b/{path}\n@@ -1,3 +1,3 @@ def {func}(x):\n     keep = 1\n-{old}\n+{new}\n"


class View:
    def __init__(self, diffs):
        self.diffs, self.asked = diffs, []

    def diff(self, sha, funcs=False, whole=False):
        self.asked.append(sha)
        return self.diffs[sha]


def world():
    """Five commits: two about the parser (one names issue #7), one typo, one about colours, one sweep."""
    rows = [("a", "Parser rejects tabs in input", ["src/parser.py", "tests/test_parser.py"], diff("src/parser.py", "parse", "    return x", "    return x.expandtabs()")),
            ("b", "Parser accepts empty input, fixes #7", ["src/parser.py"], diff("src/parser.py", "parse", "    return x", "    return x or 0")),
            ("c", "Fix typo in parser input message", ["src/parser.py"], diff("src/parser.py", "parse", "    'inptu'", "    'input'")),
            ("d", "Paint the slug blue", ["src/colour.py"], diff("src/colour.py", "paint", "    red()", "    blue()")),
            ("e", "Move parser input files", [f"src/m{i}.py" for i in range(P.MAX_FILES + 1)], "")]
    kb, diffs = KnowledgeBase(), {}
    for i, (c, message, files, d) in enumerate(rows):
        sha = c * 40
        diffs[sha] = d
        kb.apply([{"kind": "commit", "vts": i + 1, "row": (sha, i + 1, i + 1, "ann", message, ""),
                   "files": [(f, 1, 1, int("test" in f), 0) for f in files]}])
    return kb, View(diffs)


TASK = ("Parser fails on tabs in input", "Parser fails on tabs in input\nparse() returns the tabs unchanged")


def test_noise():
    assert all(map(P.is_noise, ("Fix typos", "apply ruff fixes", "Bump actions/checkout", "Merge pull request #4", "update dev dependencies",
                                "update project files", "[pre-commit.ci] autoupdate")))
    assert not any(map(P.is_noise, ("Fix closing of callbacks on CLI exit", "Add version_option message", "Update parser for empty input", "release the lock")))


def test_similar_changes_with_their_code_and_nothing_else():
    kb, view = world()
    p = P.Precedents(kb)
    shas, text = p.changes(view, *TASK, ["src/parser.py"], ["src/parser.py"], hide={7})
    assert shas == ["a" * 40]                                               # not the typo, the sweep, or the task's own issue
    assert "+    return x.expandtabs()" in text and "tests changed with it: tests/test_parser.py" in text
    assert "#7" not in text and "or 0" not in text and "blue" not in text
    assert "b" * 40 in p.changes(view, *TASK, ["src/parser.py"], ["src/parser.py"])[0]
    short = p.changes(view, *TASK, ["src/parser.py"], ["src/parser.py"], code=False)[1]
    assert "changed: src/parser.py (parse)" in short and "expandtabs" not in short


def test_a_task_that_resembles_nothing_gets_nothing():
    kb, view = world()
    assert P.Precedents(kb).changes(view, "Docker volume prune", "Docker volume prune ignores labels", [], []) == ([], "")


def test_placebo_is_unrelated_and_repeatable():
    kb, view = world()
    p = P.Precedents(kb)
    p.refresh()
    ranked = [(5, "a" * 40)]
    got = p._placebo(view, ["x" * 150], ranked, ["src/parser.py"], set(), True, "s")
    assert [s for s, _ in got] == ["d" * 40] and got == p._placebo(view, ["x" * 150], ranked, ["src/parser.py"], set(), True, "s")


def test_history_of_a_function():
    kb, view = world()
    p = P.Precedents(kb)
    assert "expandtabs" in p.history(view, "src/parser.py", "parse", hide={7}) and "or 0" not in p.history(view, "src/parser.py", "parse", hide={7})
    assert p.history(view, "src/parser.py", "missing") == ""
    assert "expandtabs" not in p.history(view, "src/parser.py", "parse", hide={7}, shuffled=True)


CODE = '''LIMIT = 3


@cached
def load(
    path,
):
    if path:
        return 1

    return 2


class Box:
    def open(self):
        return load("a")

    def close(self):
        return LIMIT


class Lid:
    def open(self):
        return "lid"
'''


class Code:
    def __init__(self, **files):
        self.f = {k.replace("__", "/") + ".py": v for k, v in files.items()}

    def files(self, source_only=True):
        return sorted(p for p in self.f if not (source_only and "test" in p))

    def exists(self, p):
        return p in self.f

    def read(self, p):
        return self.f[p]

    def outline(self, p, limit=12):
        return re.findall(r"def (\w+)", self.f[p])[:limit]


def test_lookup():
    code = Code(src__box=CODE, src__other="def load():\n    return 9\n")
    text = lambda *a, **k: find(code, *a, **k)["text"]
    assert text("load", "src/box.py").startswith("@cached\ndef load(") and text("load", "src/box.py").endswith("return 2")
    assert text("load", prefer=["src/other.py"]) == "def load():\n    return 9"
    assert "lid" in text("Lid.open") and "lid" not in text("Box.open") and text("LIMIT") == "LIMIT = 3"
    assert find(code, "nowhere") is None and find(code, "", "gone.py") is None and find(code, "", "box.py")["text"] == CODE.rstrip("\n")
    assert definitions("x = load(1)\n", "load") == []


def test_related_code():
    code = Code(src__box=CODE, src__use="from box import load\n\n\ndef go():\n    return load('b')\n", tests__test_box="def test_load():\n    assert load('') == 2\n")
    text = P.related_code(code, ["load", "unknown"], ["src/box.py"])
    assert "used in src/use.py:5: return load('b')" in text and "tested by tests/test_box.py::test_load" in text and "import" not in text
    assert P.related_code(code, ["unknown"], ["src/box.py"]) == ""


class Asks(FakeClaude):
    """Asks for `need` before it writes the patch."""

    def __init__(self, need, second="good"):
        super().__init__()
        self.need, self.second = need, second

    def create(self, **kw):
        props, user = kw["output_config"]["format"]["schema"]["properties"], kw["messages"][0]["content"]
        if "CODE YOU ASKED FOR" in user and self.second == "error":
            self.calls.append(kw)
            raise RuntimeError("overloaded")
        r = super().create(**kw)
        if "need" in props:
            r.content[0].text = json.dumps({"need": self.need, **({"edits": [], "summary": ""} if self.need else json.loads(r.content[0].text))})
        return r


def sent(fake):
    return [c["messages"][0]["content"] for c in fake.calls]


def test_asking_once_for_code(app):
    fake = Asks([{"name": "slugify", "file": ""}, {"name": "gone", "file": "src/nope.py"}])
    res = compare_knowledge(*app, START, END, arms=ARMS, llm=LLMGateway(client=fake), kinds=("issue",))
    asked = [u for u in sent(fake) if "CODE YOU ASKED FOR" in u]
    assert asked and all("=== src/app/util.py ===" in u and "def slugify" in u and "(not found in the repository)" in u for u in asked)
    row = res["tasks"][0]
    assert row["preds"]["none"]["asked"] is None and row["preds"]["ask"]["asked"][0] == {"name": "slugify", "file": "", "found": "src/app/util.py"}
    assert all(res["summary"]["arms"][a]["patch_f1"] == 1.0 for a in ARMS) and "asked for code in 1 of 1 tasks: 2 things, 1 found" in render(res)
    assert res["run"]["audit"]["high"] == 0 and not any("PROJECT KNOWLEDGE" in u for u in asked[:1])      # `ask` never sees the KB
    assert all(FIX_REPLACE not in u for u in sent(fake))


def test_not_asking_costs_no_second_request(app):
    fake = Asks([])
    res = compare_knowledge(*app, START, END, arms=("none", "ask"), llm=LLMGateway(client=fake), kinds=("issue",))
    assert len(fake.calls) == 3 or len(fake.calls) == 4         # picking files is the same request in both arms
    assert not any("CODE YOU ASKED FOR" in u for u in sent(fake)) and res["summary"]["arms"]["ask"]["patch_f1"] == 1.0


def test_no_answer_after_asking_does_not_count(app):
    res = compare_knowledge(*app, START, END, arms=("none", "ask"), llm=LLMGateway(client=Asks([{"name": "slugify", "file": ""}], "error")))
    assert res["tasks"][0]["answered"] == {"none": True, "ask": False} and res["summary"]["tasks_answered_by_all"] == 0


def test_new_arms_leave_the_old_prompts_alone(app):
    old, new = FakeClaude(), Asks([])
    compare_knowledge(*app, START, END, arms=("none", "wiki"), llm=LLMGateway(client=old))
    compare_knowledge(*app, START, END, arms=("none", "wiki") + ARMS[1:], llm=LLMGateway(client=new))
    before = [(c["system"], c["messages"]) for c in old.calls]
    assert before and all(b in [(c["system"], c["messages"]) for c in new.calls] for b in before)


def test_dry_run_estimate_includes_the_second_request(app):
    llm = LLMGateway(model="claude-haiku-5-5", mode="dry-run")
    res = compare_knowledge(*app, START, END, arms=("none", "ask"), llm=llm)
    e = res["run"]["estimate"]
    assert e["calls"]["code asked for"] == 1 and e["usd"]["code asked for"] > 0 and llm.calls["api_calls"] == 0
    assert estimate_cost(LLMGateway(client=FakeClaude()), 0) is None


@pytest.mark.parametrize("ask,fake,says", [([.1, .2], [.1, .2], "KB v2 helps"), ([.1, .2], [-.1, .1], "not shown to beat"),
                                           ([-.2, -.1], [-.1, .1], "hurts"), ([-.1, .1], [.1, .2], "no effect")])
def test_verdict(ask, fake, says):
    assert says in kb2_verdict({"kb2 vs ask": {"patch_f1": {"ci95": ask}}, "kb2 vs kb2-shuffled": {"patch_f1": {"ci95": fake}}})
    assert kb2_verdict({}) == ""
