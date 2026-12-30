"""Free: counts every bug report once. Reads the saved places of the runs of 2026-12-30, calls nothing.

    python runs/culprit/recount.py

The 138 rows of those runs hold only 115 different reports: a report closed by two or three fixes was asked once per fix.
Same project and same second of filing = the same report. A report asked more than once counts as the average of its rows
(without an LLM the rows are identical; Claude sometimes answered them differently). It is "new" only if none of its rows was seen.
"""
import json
import os
import random
from collections import defaultdict

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
RENAME = {"(git search, no LLM)": "git: same, title only", "(knowledge base, no LLM)": "KB learned"}


def read(name):
    with open(os.path.join(ROOT, "runs", name), encoding="utf-8") as f:
        return json.load(f)


def groups(reports, keep=lambda rows: True):
    by = defaultdict(list)
    for i, r in enumerate(reports):
        by[r["project"], r["now"]].append(i)
    return [ix for ix in by.values() if keep([reports[i] for i in ix])]


def share(places, by, top):
    return sum(sum(places[i] <= top for i in ix) / len(ix) for ix in by) / len(by)


def against(a, b, by, top):
    d = [sum((a[i] <= top) - (b[i] <= top) for i in ix) / len(ix) for ix in by]
    rng = random.Random(0)
    sims = sorted(sum(rng.choice(d) for _ in d) / len(d) for _ in range(4000))
    return f"{sum(d) / len(d):+.1%} [{sims[100]:+.1%}, {sims[3900]:+.1%}]"


def main():
    low, medium = read("api_2026_12/culprit_low.json"), read("api_2026_12/culprit_medium.json")
    n = len(low["reports"])
    order = list(range(n))
    random.Random(0).shuffle(order)                     # culprit_llm shuffled its rows like this
    back = [None] * n
    for i, was in enumerate(order):
        back[was] = low["reports"][i] | {"row": i}
    saved = read("culprit/result.json")["places"]       # rows of one project after the other, in the order of the file
    reports, places = [], defaultdict(list)
    for p in ("mesonbuild__meson", "yt-dlp__yt-dlp", "qutebrowser__qutebrowser"):
        reports += [r for r in back if r["project"] == p]
        for m, x in saved[f"real reports, {p}"].items():
            places[m] += x
    for llm, own in RENAME.items():                     # both runs ranked these two: the places must agree row by row
        off = sum((x if x <= 20 else 99) != low["places"][llm][r["row"]] for x, r in zip(places[own], reports))
        assert off <= 2, f"{own}: {off} rows do not match"
        print(f"check: {own}, {n - off} of {n} rows have the same place in both runs")

    kinds = {"all": lambda rows: True, "new": lambda rows: not any(r["seen"] for r in rows),
             **{p: (lambda rows, p=p: rows[0]["project"] == p) for p in ("mesonbuild__meson", "yt-dlp__yt-dlp", "qutebrowser__qutebrowser")}}
    for label, keep in kinds.items():
        by = groups(reports, keep)
        print(f"\nWITHOUT AN LLM, {label}: {len(by)} reports ({sum(map(len, by))} rows)")
        for m, x in places.items():
            print(f"  {m:<24}" + "  ".join(f"top{k} {share(x, by, k):4.0%}" for k in (1, 5, 10, 20)))
        for m in ("git: code search + log", "git: same, title only"):
            print(f"  KB learned - {m}: top5 {against(places['KB learned'], places[m], by, 5)}")
    for effort, run in (("low", low), ("medium", medium)):
        assert [(r["project"], r["now"]) for r in run["reports"]] == [(r["project"], r["now"]) for r in low["reports"]]
        by, x = groups(run["reports"]), run["places"]
        print(f"\nWITH CLAUDE, effort {effort}: {len(by)} reports")
        for m in x:
            print(f"  {m:<26} first {share(x[m], by, 1):4.0%}  top5 {share(x[m], by, 5):4.0%}")
        for a, b in (("kb20", "git20"), ("kb20", "list"), ("kb20", "git"), ("kb+git", "git"), ("kb20", "(knowledge base, no LLM)")):
            if a in x and b in x:
                print(f"  {a} - {b}: first {against(x[a], x[b], by, 1)}  top5 {against(x[a], x[b], by, 5)}")


if __name__ == "__main__":
    main()
