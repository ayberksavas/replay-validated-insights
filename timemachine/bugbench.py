"""Bug-finding benchmark: score every commit the moment it lands, rank it within its month. Host side only, no LLM.

    python -m timemachine.bugbench data/django__django --labels named --from 2020-01-01 --to 2025-07-01
    python -m timemachine.bugbench data/pallets__click --labels strict --from 2014-06-01 --to 2025-12-01

`tm replay` looks once per step, so a bug fixed days after it landed is never seen. Here each commit is scored with the
knowledge base as it was when the commit landed (events in time order, nothing later), and compared with the other
commits of the same 30 days. A commit is a bug when a fix within a year points at it: `named` (a later message names it
as the cause; docs/GROUND_TRUTH.md) or `strict` (blame of the lines a strict fix changed). Main-line commits that
change code only.
"""
import argparse
import json
import math
import os
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

from .funcrisk import auc, gain
from .gitutil import run_git, szz_introducers
from .groundtruth import DAY, Oracle
from .heuristics import WEIGHTS, KBBugs, KBChange, KBHeuristic
from .kb import KnowledgeBase, bug_weights
from .kb.events import events_from_db

METHODS = ("size", "kb_heuristic", "kb_change")


def culprits(oracle, start, end):
    """{sha: [ts of every fix that points at it]}"""
    out = defaultdict(list)
    if oracle.labels == "named":
        for sha, t in oracle.named_culprits(start, end).items():
            out[sha].append(t)
        return out
    fixes = oracle.fix_commits(start, end)
    with ThreadPoolExecutor(8) as pool:                 # blame is read-only git work
        found = list(pool.map(lambda f: szz_introducers(oracle.repo, f["sha"], meta=oracle.szz == "meta"), fixes))
    for f, shas in zip(fixes, found):
        for s in shas - {f["sha"]}:
            if not oracle._mechanical(s):
                out[s].append(f["ts"])
    return out


def score_at_landing(oracle, start, end, days=365):
    """[{group, sha, bug, lines, size, kb_heuristic, kb_change}] for the main-line code commits in [start, end)."""
    bad = culprits(oracle, start, end + days * DAY)
    main = set(run_git(oracle.repo, "rev-list", "--no-merges", "HEAD").split())
    kb, rows, facts = KnowledgeBase(), [], defaultdict(dict)
    for e in events_from_db(oracle.db):
        if e["kind"] == "commit" and e["row"][1] >= end:
            break
        kb.apply([e])
        if e["kind"] != "commit" or e["row"][1] < start or e["row"][0] not in main:
            continue
        sha, ts = e["row"][:2]
        f = KBChange.facts(kb.commit_files(sha))
        if f:
            g = (ts - start) // (30 * DAY)
            facts[g][sha] = f
            rows.append({"group": g, "sha": sha, "bug": any(ts < t <= ts + days * DAY for t in bad.get(sha, ())),
                         "lines": f["lines"], "size": f["lines"], "kb_heuristic": KBHeuristic.risk_score(kb.commit_features(sha))})
    ranked = {g: KBChange.scores(x) for g, x in facts.items()}
    for r in rows:
        r["kb_change"] = ranked[r["group"]][r["sha"]]
    return rows


def add_kb_bugs(oracle, rows):
    """Score rows with the stored kb_bugs weights (reads every commit's diff)."""
    from .learnbugs import commit_facts
    shas = [r["sha"] for r in rows]
    with ThreadPoolExecutor(8) as pool:
        found = {s: f for part in pool.map(commit_facts, [(oracle.repo, shas[i:i + 400]) for i in range(0, len(shas), 400)])
                 for s, f in part.items()}
    months = defaultdict(dict)
    for r in rows:
        months[r["group"]][r["sha"]] = {"lines": r["lines"], **found[r["sha"]]}
    got = {s: KBBugs.score(x, WEIGHTS) for m in months.values() for s, x in KBBugs.ranks(m).items()}
    for r in rows:
        r["kb_bugs"] = got[r["sha"]]


def compare(rows, methods=METHODS, top=0.2, ratio=1.25):
    by = defaultdict(list)
    for r in rows:
        by[r["group"]].append(r)
    out, kept = {}, {}
    for m in methods:
        caught, wins = {}, {None: {}, ratio: {}}
        for g, rs in by.items():
            first = sorted(rs, key=lambda r: -r[m])[:max(1, int(len(rs) * top))]
            if n := sum(r["bug"] for r in rs):
                caught[g] = (sum(r["bug"] for r in first), n)
            for q in wins:
                w = [1.0 if a[m] > b[m] else 0.5 if a[m] == b[m] else 0.0 for a in rs if a["bug"] for b in rs if not b["bug"]
                     and (q is None or abs(math.log((1 + a["lines"]) / (1 + b["lines"]))) <= math.log(q))]
                if w:
                    wins[q][g] = (sum(w), len(w))
        kept[m] = {"caught": caught, "any_size": wins[None], "same_size": wins[ratio]}
        out[m] = {"caught": sum(c for c, _ in caught.values()), "bugs": sum(n for _, n in caught.values()),
                  "any_size": auc(wins[None]), "same_size": auc(wins[ratio])}
    for m in methods:
        out[m]["against"] = {o: {k: gain(kept[o][k], kept[m][k]) for k in kept[m]} for o in methods if o != m}
    return out


def main(argv=None):
    from .cli import parse_date
    ap = argparse.ArgumentParser(prog="python -m timemachine.bugbench")
    ap.add_argument("data_dir", help="data/<slug>, with tm.db and repo/")
    ap.add_argument("--from", dest="start", required=True)
    ap.add_argument("--to", dest="end", required=True)
    ap.add_argument("--labels", choices=["strict", "named"], default="strict")
    ap.add_argument("--json", dest="json_out")
    a = ap.parse_args(argv)
    oracle = Oracle(os.path.join(a.data_dir, "tm.db"), os.path.join(a.data_dir, "repo"), labels=a.labels)
    rows = score_at_landing(oracle, parse_date(a.start), parse_date(a.end))
    add_kb_bugs(oracle, rows)
    res = compare(rows, (*METHODS, "kb_bugs"))
    print(f"{a.data_dir}: {len(rows)} code commits, {sum(r['bug'] for r in rows)} bugs ({a.labels} labels)")
    if os.path.basename(os.path.normpath(a.data_dir)) in (bug_weights.__doc__ or ""):
        print("  note: kb_bugs was fitted on this project too; for a fair score use python -m timemachine.learnbugs")
    f = lambda x: "n/a" if x is None else f"{x['auc']:.3f}"
    d = lambda x: "n/a" if x is None else f"{x['gain']:+.3f} [{x['ci95'][0]:+.3f}, {x['ci95'][1]:+.3f}]"
    for m, r in res.items():
        print(f"  {m:<13} caught in top 20%: {r['caught']}/{r['bugs']}  AUC {f(r['any_size'])}  same size {f(r['same_size'])}")
    for o in ("kb_heuristic", "size"):
        print(f"  kb_bugs vs {o}: " + "; ".join(f"{k} {d(v)}" for k, v in res["kb_bugs"]["against"][o].items()))
    if a.json_out:
        with open(a.json_out, "w", encoding="utf-8") as fh:
            json.dump({"result": res, "rows": rows}, fh)


if __name__ == "__main__":
    main()
