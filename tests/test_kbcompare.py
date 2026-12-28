"""tm kbcompare: the wiki reaches the prompt, the arms differ only in the knowledge block, the placebo is unrelated,
the task's own issue is hidden, and the paired statistics add up (fake client, no API calls)."""
import re

import pytest
from test_nextchange import app, FakeClaude, START, END      # noqa: F401 - app is a fixture
from timemachine.kb import KnowledgeBase
from timemachine.kb.facts import index_facts, own_numbers
from timemachine.kb.suggest import SOURCES, FileSuggester
from timemachine.kbcompare import SEARCH, compare_knowledge, drop_already_landed, files_verdict, paired, render, summarize
from timemachine.llm import LLMGateway
from timemachine.nextchange import mine_tasks
from timemachine.sandbox.host import SandboxError, SandboxHost
from timemachine.store import connect
from timemachine.system.wikisearch import WikiSearch, focus, split_page

ARMS = ("none", "index", "wiki", "shuffled")
FILE_ARMS = ("none", "more", "files", "wiki+files")


class Pages:
    def __init__(self, pages):
        self.pages = pages


def change(sha, subject, *lines):
    return f'<a id="c-{sha}"></a>\n### 2022-01-01 · `{sha[:7]}` · {subject}\n' + "\n".join(lines) + "\n"


WIKI = {
    "index.md": "# Knowledge base\n\nparser parser parser\n",
    "changes/2022-01.md": "# Changes in 2022-01\n\n" + change("aaaaaaaaaa", "Rewrite the parser", "- code changed: `src/app/parser.py`")
                          + change("bbbbbbbbbb", "Parser attempt for [#7](../issues/0-499.md#i-7)", "- code changed: `src/app/parser.py`")
                          + change("cccccccccc", "Polish slug colours", "- code changed: `src/app/util.py`")
                          + change("dddddddddd", "Rename shout helper", "- code changed: `src/app/util.py`"),
    "components/app.md": "# Component `app`\n\n## Modules\n\n| module | lines |\n|---|---|\n| `src/app/parser.py` | 9 |\n\n"
                         "## Recent bug fixes\n\n- parser fix for #7\n- parser fix for #8\n",
    "findings.md": '# Systemic findings\n\n## god_module\n\n<a id="f-1"></a>\n- **parser is imported by 9 modules**\n'
                   "  - scope: `src/app/parser.py`\n\n## Resolved\n\n- old parser finding\n",
}


def test_split_page():
    assert split_page("index.md", WIKI["index.md"]) == {}
    ch = split_page("changes/2022-01.md", WIKI["changes/2022-01.md"])
    assert len(ch) == 4 and ch["changes/2022-01.md#c-aaaaaaaaaa"][0] == "change"
    assert ch["changes/2022-01.md#c-bbbbbbbbbb"][1][0].endswith("Parser attempt for #7")       # link targets are dropped
    comp = split_page("components/app.md", WIKI["components/app.md"])
    assert [v[1][0] for v in comp.values()] == ["Component `app`: Modules", "Component `app`: Recent bug fixes"]
    f = split_page("findings.md", WIKI["findings.md"])
    assert list(f) == ["findings.md#f-1"] and f["findings.md#f-1"][1][0] == "god_module"         # resolved ones are not sections


def test_retrieve_finds_hides_and_stays_in_budget():
    s = WikiSearch(Pages(dict(WIKI)))
    got = s.retrieve("the parser crashes", paths=["src/app/parser.py"])
    text = "\n".join(g["text"] for g in got)
    assert "Rewrite the parser" in text and "Parser attempt" in text and "god_module" in text and "slug" not in text
    hidden = "\n".join(g["text"] for g in s.retrieve("the parser crashes", paths=["src/app/parser.py"], hide={7}))
    assert "#7" not in hidden and "Parser attempt" not in hidden and "parser fix for #8" in hidden
    assert sum(len(g["text"]) for g in s.retrieve("the parser crashes", budget=120)) <= 120
    long = ["title"] + [f"line {i} filler" for i in range(50)] + ["the needle line"]
    cut = focus(long, {"needle"}, (), 60)
    assert cut.startswith("title") and "needle" in cut and len(cut) <= 60


def test_refresh_is_incremental_and_forgets():
    p = Pages(dict(WIKI))
    s = WikiSearch(p)
    assert s.refresh() == 7 and s.refresh() == 0
    p.pages["changes/2022-01.md"] = "# Changes in 2022-01\n\n" + change("aaaaaaaaaa", "Rewrite the lexer")
    assert s.refresh() == 1
    assert not any("slug" in g["text"] for g in s.retrieve("slug colours"))


def test_placebo_is_unrelated_same_kind_and_deterministic():
    s = WikiSearch(Pages(dict(WIKI)))
    kw = dict(paths=["src/app/parser.py"], budget=10_000)
    real, fake = s.retrieve("rewrite parser", **kw), s.retrieve("rewrite parser", shuffled=True, seed="t", **kw)
    assert not {g["id"] for g in real} & {g["id"] for g in fake}
    assert fake and fake == s.retrieve("rewrite parser", shuffled=True, seed="t", **kw)
    assert any("util.py" in g["text"] for g in fake if g["kind"] == "change")


def test_index_facts_and_hidden_numbers():
    kb = KnowledgeBase()
    issue = lambda n, title, body="", pr=0: {"kind": "issue", "vts": n, "row": (n, pr, n, "u", title, body)}
    commit = lambda sha, ts, msg, path: {"kind": "commit", "vts": ts, "row": (sha, ts, ts, "ann", msg, ""), "files": [(path, 1, 1, 0, 0)]}
    kb.apply([issue(1, "Parser crashes on tabs"), issue(2, "Parser crashes on empty input"), issue(3, "Repair", "Fixes #2", 1),
              issue(20, "Unrelated", "see #2"),
              commit("a" * 40, 30, "Fix tabs, fixes #1", "parser.py"), commit("b" * 40, 40, "Fix try for #2", "secret.py"),
              commit("c" * 40, 50, "Fix again (#3)", "parser.py")])
    hide = own_numbers(kb, 2)
    assert hide == {2, 3}                                             # #20 only mentions the issue
    text = index_facts(kb, "Parser crashes on empty input", ["parser.py", "new.py"], hide=hide)
    assert "parser.py: 2 commits, 2 bug fixes, 1 authors" in text and "new.py: no history" in text
    assert "#1 Parser crashes on tabs -> changed parser.py" in text
    assert "secret.py" not in text and "Fix again" not in text


def test_four_arms_differ_only_in_the_knowledge(app):
    db, repo = app
    fake = FakeClaude()
    res = compare_knowledge(db, repo, START, END, arms=ARMS, kinds=("issue", "pr"), llm=LLMGateway(client=fake),
                            options={"knowledge_chars": 400})       # small, so unrelated sections are left for the placebo
    s = res["summary"]
    assert s["tasks"] == s["tasks_answered_by_all"] == 2 and list(s["arms"]) == [SEARCH, *ARMS]
    assert all(s["arms"][a]["hit@1"] == s["arms"][a]["patch_f1"] == 1.0 for a in ARMS)
    assert s["pairs"]["wiki vs none"]["patch_f1"]["same"] == 2 and "No effect shown" in s["verdict"]
    assert res["run"]["audit"]["high"] == 0
    prompts = {}
    for c in fake.calls:                    # the first task (issue #1), file-picking request, per arm in order
        user, system = c["messages"][0]["content"], c["system"][0]["text"]
        if "CANDIDATE FILES:" in user and "TASK (issue #1)" in user:
            prompts[ARMS[len(prompts)]] = (user, system)
    strip = lambda u: re.sub(r"^PROJECT KNOWLEDGE.*?(?=^TASK \()", "", u, flags=re.S | re.M)
    base = prompts["none"][0]
    assert "PROJECT KNOWLEDGE" not in base + prompts["none"][1]
    assert all(strip(u) == base for u, _ in prompts.values())
    assert len({prompts[a][1] for a in ARMS[1:]}) == 1                 # the same instructions with any knowledge
    assert "File history so far" in prompts["index"][0] and "parser" in prompts["wiki"][0].split("TASK (")[0]
    assert all("Handle empty input" not in u for u, _ in prompts.values())     # the real fix is still in the future
    assert "wiki vs shuffled" in render(res)


def test_unanswered_tasks_do_not_count(app):
    db, repo = app
    res = compare_knowledge(db, repo, START, END, llm=LLMGateway(mode="dry-run"))
    s = res["summary"]
    assert s["tasks"] == 1 and s["tasks_answered_by_all"] == 0 and s["pairs"] == {} and s["verdict"].startswith("No verdict")
    assert "dry run" in render(res)
    with pytest.raises(ValueError):
        compare_knowledge(db, repo, START, END, arms=("wikki",))


def test_an_expired_login_is_reported_not_hidden(app):
    db, repo = app

    class WorkloadIdentityError(Exception):
        pass

    class Expired(FakeClaude):
        def create(self, **kw):
            self.calls.append(kw)
            raise WorkloadIdentityError("Refresh token expired")

    fake = Expired()
    res = compare_knowledge(db, repo, START, END, llm=LLMGateway(client=fake))
    assert len(fake.calls) == 1                     # no point in trying every request
    assert "FAILED" in render(res) and "expired" in render(res) and "dry run" not in render(res)


def test_wiki_arm_without_the_monitoring_system_fails_loudly(app):
    db, repo = app
    t = mine_tasks(db, repo, START, END)[0]
    with SandboxHost(db, repo, "claude_insight", code_snapshot=True) as h:
        h.advance(t["T"], snapshot=True)
        with pytest.raises(SandboxError, match="monitoring system"):
            h.predict_change(t, 3, knowledge="wiki")


def test_change_that_already_landed_is_dropped(tmp_path):
    db = connect(str(tmp_path / "x.db"))
    for sha, ts, msg in (("a", 10, "Handle empty input in parser (#5)"), ("b", 20, "Handle empty input in parser (#6)"), ("c", 30, "Fix tests"), ("d", 40, "Fix tests")):
        db.execute("INSERT INTO commits VALUES(?,?,?,?,?,?)", (sha, ts, ts, "u", msg, ""))
    db.commit(); db.close()
    keep, dropped = drop_already_landed(str(tmp_path / "x.db"), [{"sha": "b", "ts": 20}, {"sha": "d", "ts": 40}])
    assert [t["sha"] for t in keep] == ["d"] and dropped == 1


def rows(diffs):
    arm = lambda v: {"hit@1": 0.0, "hit@3": 0.0, "recall@5": 0.0, "mrr": 0.0, "patch_f1": v, "patched": 1.0}
    return [{"answered": dict.fromkeys(ARMS, True), "in_shortlist": 1.0, "offered": dict.fromkeys(ARMS, 1.0),
             "scores": {SEARCH: arm(0.0), "none": arm(0.2), "index": arm(0.2), "wiki": arm(0.2 + w), "shuffled": arm(0.2 + s)}} for w, s in diffs]


def test_paired_statistics_and_verdict():
    p = paired(rows([(0.3, 0), (0.1, 0), (-0.1, 0), (0, 0)]), "wiki", "none", "patch_f1")
    assert p["diff"] == 0.075 and (p["better"], p["worse"], p["same"]) == (2, 1, 1) and p["ci95"][0] < 0.075 < p["ci95"][1]
    says = lambda d: summarize(rows(d), ARMS)["verdict"]
    assert says([(0.3, 0.0)] * 10).startswith("The wiki helps")
    assert says([(0.3, 0.3)] * 10).startswith("Better than no wiki, but")       # the placebo gains as much
    assert says([(-0.1, 0.0)] * 10).startswith("The wiki hurts")
    r = rows([(0.3, 0), (0.3, 0)])
    r[0]["answered"]["shuffled"] = False
    assert summarize(r, ARMS)["tasks_answered_by_all"] == 1


class Code:
    def __init__(self, *paths):
        self.paths = set(paths)

    def exists(self, p):
        return p in self.paths


def history(*commits, issues=()):
    kb = KnowledgeBase()
    kb.apply([{"kind": "issue", "vts": 1, "row": (n, 0, 1, "u", title, "")} for n, title in issues]
             + [{"kind": "commit", "vts": i, "row": (f"{i:040d}", i, i, "ann", msg, ""),
                 "files": [(p, 1, 1, int(p.startswith("tests/")), 0) for p in files]} for i, (msg, files) in enumerate(commits, 10)])
    return kb


def test_suggested_files_come_from_history_and_imports():
    kb = history(("Speed up", ["a.py", "partner.py", "tests/test_a.py"]), ("Repair tabs, fixes #1", ["tabs.py"]),
                 ("Handle unicode width", ["width.py"]), ("Try for #5", ["a.py", "secret.py"]),
                 ("Reformat", ["a.py"] + [f"x{i}.py" for i in range(40)]), ("Drop", ["a.py", "gone.py"]),
                 issues=[(1, "Tabs crash the reader"), (5, "Tabs and unicode crash")])
    code = Code("a.py", "partner.py", "tabs.py", "width.py", "secret.py", "user.py", "x1.py", "tests/test_a.py")
    arch = type("Arch", (), {"edges": {"user.py": {"a.py"}}})()
    files, by = FileSuggester(kb).suggest("Tabs and unicode crash", ["a.py"], code, arch, hide={5}, k=10, used=SOURCES)
    assert {**by, "commits": set(by["commits"])} == {"cochange": ["partner.py"], "issues": ["tabs.py"],
                                                     "commits": {"tabs.py", "width.py"}, "imports": ["user.py"]}
    assert set(files) == {"partner.py", "tabs.py", "width.py", "user.py"}      # not: secret, gone, tests, reformatted, a.py
    assert files[0] == "tabs.py"                                               # two sources agree on it
    assert set(FileSuggester(kb).suggest("Tabs and unicode crash", ["a.py"], code, arch, hide={5})[0]) == {"tabs.py", "width.py"}
    assert "secret.py" in FileSuggester(kb).suggest("Tabs and unicode crash", ["a.py"], code, arch, k=10)[0]


def test_suggester_is_incremental():
    kb = history(("Speed up", ["a.py", "b.py"]))
    s, code = FileSuggester(kb), Code("a.py", "b.py", "c.py")
    assert s.suggest("x", ["a.py"], code, used=SOURCES)[0] == ["b.py"]
    kb.apply([{"kind": "commit", "vts": 99, "row": ("f" * 40, 99, 99, "ann", "More", ""), "files": [("a.py", 1, 1, 0, 0), ("c.py", 1, 1, 0, 0)]}])
    assert set(s.suggest("x", ["a.py"], code, used=SOURCES)[0]) == {"b.py", "c.py"}


def test_file_arms_only_add_candidates(app):
    db, repo = app
    fake = FakeClaude()
    res = compare_knowledge(db, repo, START, END, arms=FILE_ARMS, kinds=("issue", "pr"), llm=LLMGateway(client=fake),
                            options={"change_pool": 1, "extra_files": 1})
    first, row = res["tasks"]
    assert set(first["added"]) == {"more"}               # no earlier commit or issue shares words with it: nothing is suggested
    assert row["added"]["files"] == row["added"]["wiki+files"] == ["src/app/parser.py"] and row["shortlist"] == ["src/app/cli.py"]
    picks = [c["messages"][0]["content"] for c in fake.calls if "CANDIDATE FILES:" in c["messages"][0]["content"]]
    none, files, both = [u for u in picks if "TASK (pr #3)" in u]       # "more" adds the same file here: one request
    assert "PROJECT KNOWLEDGE" not in files and files.startswith(none + "\nf2 src/app/parser.py")    # the same request, one more line
    assert "PROJECT KNOWLEDGE" in both
    assert res["run"]["audit"]["high"] == 0
    assert "KB files" in res["summary"]["files_verdict"] and "with the extra candidates" in render(res)


def test_files_verdict():
    says = lambda none, more: files_verdict({"files vs none": {"patch_f1": {"ci95": none}}, "files vs more": {"patch_f1": {"ci95": more}}})
    assert says([0.1, 0.2], [0.1, 0.2]).startswith("The KB's files help")
    assert "not an equally long list" in says([0.1, 0.2], [-0.1, 0.1])
    assert "worse than as many" in says([-0.1, 0.1], [-0.2, -0.1])
    assert "no effect" in says([-0.1, 0.1], [-0.1, 0.1]) and files_verdict({}) == ""


class FailsFirst(FakeClaude):
    """The first patch of every task does not match the file; `second` says what the retry answers."""

    def __init__(self, second="good"):
        super().__init__()
        self.second = second

    def create(self, **kw):
        user = kw["messages"][0]["content"]
        retry = "YOUR FIRST ANSWER" in user
        if retry and self.second == "error":
            self.calls.append(kw)
            raise RuntimeError("overloaded")
        r = super().create(**kw)
        if "CANDIDATE FILES:" not in user and (not retry or self.second == "bad"):
            r.content[0].text = r.content[0].text.replace('"find": "', '"find": "nowhere ')
        return r


def run_retry(app, second, **options):
    fake = FailsFirst(second)
    res = compare_knowledge(*app, START, END, arms=("none", "index"), llm=LLMGateway(client=fake), options=options)
    return res, [c["messages"][0]["content"] for c in fake.calls]


def test_retry_shows_the_problem_once_in_every_arm(app):
    res, sent = run_retry(app, "good")
    assert not any("YOUR FIRST ANSWER" in u for u in sent) and res["summary"]["arms"]["none"]["patched"] == 0      # off by default
    res, sent = run_retry(app, "good", patch_retry=True)
    asked = [u for u in sent if "YOUR FIRST ANSWER" in u]
    assert len(asked) == 2 and all("edit 1: find does not occur in the file" in u and "nowhere" in u for u in asked)
    assert all(res["summary"]["arms"][a]["patch_f1"] == 1.0 for a in ("none", "index"))
    assert res["summary"]["retries"] == {"none": {"fixed": 1}, "index": {"fixed": 1}} and "retried patches" in render(res)
    assert res["run"]["audit"]["high"] == 0


def test_retry_that_fails_again_or_gets_no_answer(app):
    res, sent = run_retry(app, "bad", patch_retry=True)
    assert sum("YOUR FIRST ANSWER" in u for u in sent) == 2                                    # never a third request
    assert res["summary"]["tasks_answered_by_all"] == 1 and res["summary"]["arms"]["none"]["patched"] == 0
    res, _ = run_retry(app, "error", patch_retry=True)
    assert res["summary"]["tasks_answered_by_all"] == 0                                        # an API error is not a bad patch
