"""Free: reads the saved answers of risky.py. (1) packed against plain on the months both finished, (2) kb_bugs first, Haiku only on the rest.

    python runs/api_2026_12/risky_compare.py
"""
import json, sys
sys.path[:0] = [".", "runs/api_2026_12"]
import risky as R
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from timemachine.bugbench import compare
from timemachine.heuristics import KBBugs, mean_ranks

if __name__ == "__main__":
    saved = json.load(open("runs/api_2026_12/risky.json"))
    with ProcessPoolExecutor(14) as pool:
        rows = R.load(R.P, pool)
    W = json.load(open("runs/bugbench/learnbugs.json"))["weights"]; repo = {p.split("/")[1]: p + "/repo" for p, *_ in R.P}
    by = defaultdict(list)
    for r in rows:
        if r["group"] in saved["months"]:
            r["kb_bugs"] = KBBugs.score(r["ranks"], W[r["repo"]]); by[r["group"]].append(r)
    jobs = lambda n: [(repo[by[g][0]["repo"]], [r["sha"] for r in by[g]][i:i + n]) for g in saved["months"] for i in range(0, len(by[g]), n)]
    packed, _, _ = R.run(jobs(20), "dry-run", 1, "packed"); plain, _, _ = R.run(jobs(1), "dry-run", 1, "plain")
    both = [g for g in saved["months"] if all(r["sha"] in plain and r["sha"] in packed for r in by[g])]
    out, cascade = [], []
    for g in both:
        for r, a, b in zip(by[g], *(mean_ranks([m[r["sha"]] for r in by[g]]) for m in (packed, plain))):
            k = 1e-6 * r["kb_bugs"]
            out.append({**{x: r[x] for x in ("group", "bug", "lines", "size", "kb_bugs")}, "packed": a + k, "plain": b + k})
    c = compare(out, ("size", "kb_bugs", "packed", "plain"))
    print(f"months finished by both: {len(both)}, {len(out)} commits, {c['size']['bugs']} bugs")
    for m, x in c.items():
        print(f"  {m:<8} caught {x['caught']}  AUC {x['any_size']['auc']:.3f}  same size {x['same_size']['auc']:.3f}")
    print("  packed vs plain:", {k: (v["gain"], v["ci95"]) for k, v in c["packed"]["against"]["plain"].items()})
    print("\nkb_bugs first, Haiku only on the riskiest share (all months; a look after the fact)")
    for share in (0.3, 0.4, 0.5, 0.7, 1.0):
        rs = []
        for g in saved["months"]:
            k, h = mean_ranks([r["kb_bugs"] for r in by[g]]), mean_ranks([packed[r["sha"]] for r in by[g]])
            rs += [{**{x: r[x] for x in ("group", "bug", "lines", "size")}, "s": (2 + b + a if a >= 1 - share else a)} for r, a, b in zip(by[g], k, h)]
        x = compare(rs, ("size", "s"))["s"]
        print(f"  Haiku reads {share:4.0%}: caught {x['caught']}/{x['bugs']}  AUC {x['any_size']['auc']:.3f}  same size {x['same_size']['auc']:.3f}")
