"""How relevant is the knowledge each version of `tm kbcompare` sends? Free: a stand-in answers instead of Claude.

    python runs/kbcompare/kb2_relevance.py data/spacetelescope__jwst 2024-01-01 2026-12-01 [--limit 50] [--json out.json]

The stand-in picks the right files whenever they are among the candidates and writes no patch, so the text of the
patch request is exactly what Claude would get after a good pick. For each version, over the same issues:
- chars        length of the knowledge text in the patch request, and how often there is any
- function     share of issues where it shows or names a function that the real fix changed
- new words    share of the words in the lines the real fix added, among those that are neither in the task nor in the
               files shown, that the knowledge contains: what Claude could learn from it and nowhere else
"""
import argparse
import json
import os
import re
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
from timemachine.gitutil import run_git  # noqa: E402
from timemachine.kb.bm25 import tokenize  # noqa: E402
from timemachine.kbcompare import compare_knowledge  # noqa: E402
from timemachine.llm import LLMGateway  # noqa: E402
from timemachine.nextchange import mine_tasks  # noqa: E402

ARMS = ("none", "index", "wiki", "shuffled", "kb2", "kb2-shuffled")


class StandIn:
    def __init__(self, targets):
        self.targets, self.sent = targets, []
        self.beta = SimpleNamespace(messages=self)
        self.messages = self

    def create(self, **kw):
        user = kw["messages"][0]["content"]
        if "files" in kw["output_config"]["format"]["schema"]["properties"]:
            number = int(re.search(r"^TASK \(\w+ #(\d+)\)", user, re.M).group(1))
            files = dict(re.findall(r"^(f\d+) (\S+) \(\d+ lines\)", user, re.M))
            right = [i for i, p in files.items() if p in self.targets[number]] or list(files)[:1]
            out = {"files": [{"id": i, "confidence": 90 - n, "where": ""} for n, i in enumerate(right[:2])]}
        else:
            self.sent.append(user)
            out = {"need": [], "edits": [], "summary": "stand-in"}
        usage = SimpleNamespace(input_tokens=0, output_tokens=0, cache_creation_input_tokens=0, cache_read_input_tokens=0)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=json.dumps(out))], stop_reason="end_turn", usage=usage)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("data"); ap.add_argument("start"); ap.add_argument("end")
    ap.add_argument("--limit", type=int); ap.add_argument("--json")
    ap.add_argument("--arms", default=",".join(ARMS), help="the first one must be none")
    a = ap.parse_args()
    arms = tuple(a.arms.split(","))
    from timemachine.cli import parse_date
    db, repo = os.path.join(a.data, "tm.db"), os.path.join(a.data, "repo")
    start, end = parse_date(a.start), parse_date(a.end)
    targets = {}
    for t in mine_tasks(db, repo, start, end, ("issue",)):
        targets.setdefault(t["number"], set()).update(t["target"])
    fake, rows, seen = StandIn(targets), [], [0]

    def on_task(row):
        sent, seen[0] = fake.sent[seen[0]:], len(fake.sent)
        if len(sent) != len(arms):
            return
        t = row["task"]
        diff = run_git(repo, "-c", "diff.python.xfuncname=^[ \t]*((class|(async[ \t]+)?def)[ \t].*)$", "show", "--format=", "-U0", "--no-color", t["sha"], "--", *t["target"])
        funcs = set(re.findall(r"^@@ .*@@.*?(?:def|class) (\w+)", diff, re.M))
        added = set(tokenize("\n".join(l[1:] for l in diff.splitlines() if l.startswith("+") and not l.startswith("+++"))))
        base = sent[0][sent[0].index("TASK ("):]
        new = added - set(tokenize(base))
        r = {}
        for arm, user in zip(arms, sent):
            k = user[:user.index("TASK (")]
            r[arm] = {"chars": len(k), "function": any(re.search(rf"\b{re.escape(f)}\b", k) for f in funcs) if funcs else None,
                      "new words": len(new & set(tokenize(k))) / len(new) if new else None}
        rows.append({"number": t["number"], "title": t["title"], **r})

    compare_knowledge(db, repo, start, end, arms=arms, limit=a.limit, llm=LLMGateway(client=fake), on_task=on_task)
    print(f"{len(rows)} issues\n{'':14}{'chars':>8}{'any text':>10}{'function':>10}{'new words':>11}{'per 1,000 chars':>17}")
    for arm in arms[1:]:
        mean = lambda key: (lambda v: sum(v) / len(v) if v else 0)([r[arm][key] for r in rows if r[arm][key] is not None])
        print(f"{arm:14}{mean('chars'):8.0f}{sum(r[arm]['chars'] > 0 for r in rows) / len(rows):10.0%}{mean('function'):10.0%}"
              f"{mean('new words'):11.1%}{1000 * mean('new words') / max(1, mean('chars')):17.1%}")
    if a.json:
        json.dump({"rows": rows, "sent": fake.sent}, open(a.json, "w", encoding="utf-8"), indent=1)


if __name__ == "__main__":
    main()
