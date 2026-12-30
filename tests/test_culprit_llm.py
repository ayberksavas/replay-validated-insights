"""Claude looking for a culprit: what it may see, how its answers are read (fake gateway, no API)."""
import json

from conftest import ts
from test_culprit import project  # noqa: F401 - the shared fixture repo
from timemachine.culprit import load
from timemachine.culprit_llm import TURNS, Git, ask, compare, report_text


class Fake:
    def __init__(self, *answers):
        self.answers, self.requests = list(answers), []

    def call(self, req):
        self.requests.append(json.loads(json.dumps(req)))
        text = json.dumps(self.answers.pop(0) if len(self.answers) > 1 else self.answers[0])
        return {"text": text, "content": [{"type": "text", "text": text}]}


def job(project):  # noqa: F811
    path, bad, late, fix = project
    p, now = load(path), ts("2020-02-20")
    year = [(s, "2020-01-01", c["message"].split("\n")[0]) for s, c in zip(p.shas, p.c) if c["ts"] <= now]
    names = [s for s, *_ in year]
    return {"q": {"title": f"Crash since {bad}", "body": f"- [x] read the rules\nsee https://x.y/{bad}", "now": now}, "repo": p.repo, "right": [bad],
            "year": year, "short": {"kb": names[::-1], "git": names}}, bad, late, fix


def test_lookups_never_show_the_future(project):  # noqa: F811
    j, bad, late, fix = job(project)
    git = Git(j["repo"], j["q"]["now"])
    assert "Speed up basket totals" in git.look("messages", "basket") and "round prices" not in git.look("messages", "basket")
    assert git.look("changed", "round(") == "" and "round" not in git.look("code", "return")
    assert "round prices" not in git.look("file", "basket.py")
    assert git.look("show", late) == "" and git.look("show", fix) == "" and "items[0]" in git.look("show", bad)
    assert git.look("show", "HEAD") == "" and git.look("show", "--all") == ""      # HEAD is a later commit


def test_the_report_does_not_name_the_commit(project):  # noqa: F811
    j, bad, *_ = job(project)
    text = report_text(j["q"])
    assert bad not in text and "https" not in text and "[x]" not in text and "Crash since" in text


def test_versions_and_their_answers(project):  # noqa: F811
    j, bad, *_ = job(project)
    n = [s for s, *_ in j["year"]].index(bad) + 1
    assert ask("list", j, Fake({"best": [f"c{n}", "c99"], "why": ""})) == ([bad], 1)
    fake = Fake({"best": ["c1"], "why": ""})
    assert ask("kb20", j, fake) == ([j["short"]["kb"][0]], 1) and "round prices" not in fake.requests[0]["user"]
    fake = Fake({"ask": [{"kind": "messages", "text": "basket"}], "best": [], "why": ""}, {"ask": [], "best": [bad[:10], "nonsense"], "why": ""})
    assert ask("git", j, fake) == ([bad, None], 2)
    assert "Speed up basket totals" in fake.requests[1]["turns"][0]["user"] and "knowledge base" not in fake.requests[0]["prefix"]
    fake = Fake({"ask": [{"kind": "messages", "text": "x"}], "best": [], "why": ""})
    assert ask("kb+git", j, fake) == ([], TURNS) and "knowledge base suggests" in fake.requests[0]["prefix"]


def test_compare():
    r = compare({"a": [1, 1, 9, 2], "b": [9, 9, 1, 3]}, "a", "b")
    assert (r["up"], r["down"], r["gain"]) == (2, 1, 0.25)
