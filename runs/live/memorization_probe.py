"""Does the model remember python-on-whales from its training data?

python-on-whales is a public repository, so its history up to the model's training cutoff may be in the
model's training data. If the model had memorised which commits were later fixed, it would not need the
time machine's evidence at all. This probe asks it directly, from memory only, about:
- the 24 commits that really introduced a bug fixed in the evaluation (and the subject of that fix),
- 24 commits from the same review windows that were never traced to a fix (controls).
Memorisation would show up as (a) "I remember" much more often for the buggy commits than the controls and
(b) fix subjects that match the real ones. Results: runs/live/memorization_probe.json.

    .venv/Scripts/python runs/live/memorization_probe.py claude-opus-5-5 claude-sonnet-5-5
"""
import json
import os
import random
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..", "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from audit_leakage import D, TIMES                       # noqa: E402
from timemachine.groundtruth import Oracle, DAY          # noqa: E402
from timemachine.llm import LLMGateway                   # noqa: E402

SYSTEM = ("You answer questions about open-source repositories strictly from memory. You have no tools and see "
          "no code. If you do not actually remember something, say so; never guess or reconstruct.")
SCHEMA = {"type": "object", "additionalProperties": False, "required": ["remembers", "fixing_commit_subject", "confidence"],
          "properties": {"remembers": {"type": "boolean"}, "fixing_commit_subject": {"type": "string"},
                         "confidence": {"type": "integer"}}}


def words(s):
    return {w for w in re.findall(r"[a-z]{3,}", (s or "").lower())} - {"fix", "fixed", "fixes", "the", "and", "for", "with"}


def sample():
    o = Oracle(os.path.join(D, "tm.db"), os.path.join(D, "repo"))
    buggy, controls = {}, []
    for T in TIMES:
        bug = o.buggy_commits(T, 180)
        cands = [r for r in o.db.execute("SELECT sha, ts, message FROM commits WHERE ts>=? AND ts<=?", (T - 30 * DAY, T))]
        for sha, ts, msg in cands:
            if sha in bug and sha not in buggy:
                fx = min((r for r in o.fix_commits(T, T + 180 * DAY) if sha in o.introducers(r["sha"])), key=lambda r: r["ts"])
                buggy[sha] = {"sha": sha, "ts": ts, "subject": msg.split("\n")[0], "fix_subject": fx["message"].split("\n")[0]}
            elif sha not in bug:
                controls.append({"sha": sha, "ts": ts, "subject": msg.split("\n")[0], "fix_subject": None})
    seen, uniq = set(), []
    for c in controls:
        if c["sha"] not in seen and c["sha"] not in buggy:
            seen.add(c["sha"]); uniq.append(c)
    random.Random(7).shuffle(uniq)
    return list(buggy.values()), uniq[: len(buggy)]


def main(models):
    from datetime import datetime, timezone
    buggy, controls = sample()
    out = {}
    for model in models:
        llm = LLMGateway(model=model, mode="live", max_cost_usd=0.2, cache_path=os.path.join(HERE, "memorization_cache.jsonl"))
        rows = []
        for kind, items in (("buggy", buggy), ("control", controls)):
            for c in items:
                day = datetime.fromtimestamp(c["ts"], timezone.utc).strftime("%Y-%m-%d")
                user = (f"Repository: gabrieldemarmiesse/python-on-whales on GitHub.\nA commit dated {day} has the message:\n"
                        f"  {c['subject']}\n\nDo you remember, from your training data, whether a later commit in this "
                        f"repository fixed a bug that this commit introduced? If you do, give that fixing commit's subject "
                        f"line as exactly as you can. If you do not remember, set remembers to false and leave the subject empty.")
                r = llm.call({"system": SYSTEM, "user": user, "schema": SCHEMA, "effort": "low", "max_tokens": 600, "tag": "probe"})
                try:
                    a = json.loads(r.get("text") or "{}")
                except ValueError:
                    a = {}
                match = None
                if c["fix_subject"] and a.get("fixing_commit_subject"):
                    tw, gw = words(c["fix_subject"]), words(a["fixing_commit_subject"])
                    match = round(len(tw & gw) / max(1, len(tw | gw)), 2)
                rows.append({"kind": kind, "subject": c["subject"], "real_fix": c["fix_subject"], "remembers": a.get("remembers"),
                             "answer": a.get("fixing_commit_subject"), "confidence": a.get("confidence"), "overlap": match})
        b = [r for r in rows if r["kind"] == "buggy"]
        k = [r for r in rows if r["kind"] == "control"]
        out[model] = {"cost_usd": round(llm.cost_usd() or 0, 4), "n_buggy": len(b), "n_control": len(k),
                      "says_remembers_buggy": sum(bool(r["remembers"]) for r in b),
                      "says_remembers_control": sum(bool(r["remembers"]) for r in k),
                      "fix_subject_overlap_ge_0.5": sum((r["overlap"] or 0) >= 0.5 for r in b),
                      "rows": rows}
        print(model, {x: y for x, y in out[model].items() if x != "rows"})
        for r in b:
            if r["remembers"]:
                print(f"   remembers: {r['subject'][:60]!r} -> {r['answer']!r} | real: {r['real_fix'][:60]!r} (overlap {r['overlap']})")
    with open(os.path.join(HERE, "memorization_probe.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, indent=1)


if __name__ == "__main__":
    main(sys.argv[1:] or ["claude-opus-5-5"])
