"""Rescore saved `--json` replay runs under other labels, without rerunning any predictor or LLM. Host side only.

    python -m timemachine.rescore data/<slug> run.json [...] [--labels keyword|strict]

Every saved step holds what each predictor flagged, so only the positives are recomputed. The `largest_change`
baseline is added from the store (it needs no run). Numbers are pooled over every replay point with candidates.
With --labels keyword the saved predictors score exactly as they did in the run.
"""
import argparse
import json
import os

from .groundtruth import Oracle, LABELS, DAY
from .metrics import pool_step, pooled

SIZE = "largest_change"


def _largest(oracle, shas, n_top):
    """(flags for risk, flags for tests, tests pool): the same rule as heuristics.LargestChange."""
    risk, tests = {}, {}
    for s in shas:
        fs = oracle.db.execute("SELECT added,deleted,is_test,is_doc FROM commit_files WHERE sha=?", (s,)).fetchall()
        code = [f for f in fs if not f["is_test"] and not f["is_doc"]]
        lines = sum((f["added"] or 0) + (f["deleted"] or 0) for f in code)
        docs_only = bool(fs) and all(f["is_doc"] for f in fs)
        risk[s] = -10.0 if docs_only or not code else float(lines)
        if code and not docs_only and not any(f["is_test"] for f in fs):
            tests[s] = float(lines)
    top = lambda d: sorted(d, key=lambda s: -d[s])[:n_top]      # ties keep candidate order, as in evaluate._top
    return top(risk), top(tests), set(tests)


def rescore(oracle, run, window_days=180, lookback_days=30, cache=None):
    """{predictor: {"risky": pooled, "tests": pooled}} for one saved run."""
    cache = {} if cache is None else cache
    rows = {}
    for st in run["steps"]:
        T, by = st["T"], st.get("by_predictor") or {}
        if not by:
            continue
        shas = [r["sha"] for r in oracle.db.execute("SELECT sha FROM commits WHERE ts>=? AND ts<=? ORDER BY ts, sha",
                                                     (T - lookback_days * DAY, T))]
        if len(shas) != st["candidates"]:
            raise ValueError(f"step T={T} had {st['candidates']} candidates, the store gives {len(shas)}: wrong repo or lookback")
        if T not in cache:
            cache[T] = (set(oracle.buggy_commits(T, window_days)) & set(shas),
                        set(oracle.untested_later_covered(T, window_days, set(shas))))
        buggy, covered = cache[T]
        risk, tests, pool = _largest(oracle, shas, st.get("n_top") or max(1, int(len(shas) * 0.2)))     # older runs: the default top 20%
        flags = {n: ([f["sha"] for f in p["risky"]], [f["sha"] for f in p["tests"]], p.get("tests_pool")) for n, p in by.items()}
        flags[SIZE] = (risk, tests, len(pool))
        for n, (r, t, tpool) in flags.items():
            out = rows.setdefault(n, {"risky": [], "tests": []})
            out["risky"].append(pool_step(r, buggy, len(shas)))
            out["tests"].append(pool_step(t, covered, tpool))
    return {n: {k: pooled(v) for k, v in r.items()} for n, r in rows.items()}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m timemachine.rescore")
    ap.add_argument("data_dir", help="data/<slug>, with tm.db and repo/")
    ap.add_argument("files", nargs="+")
    ap.add_argument("--labels", choices=LABELS, default="strict")
    ap.add_argument("--window-days", type=int, default=180)
    ap.add_argument("--lookback-days", type=int, default=30)
    ap.add_argument("--json", dest="json_out")
    a = ap.parse_args(argv)
    oracle = Oracle(os.path.join(a.data_dir, "tm.db"), os.path.join(a.data_dir, "repo"), a.labels)
    cache, everything = {}, {}
    for f in a.files:
        with open(f, encoding="utf-8") as fh:
            res = everything[f] = rescore(oracle, json.load(fh), a.window_days, a.lookback_days, cache)
        print(f"\n{f}  (labels: {a.labels})")
        for n, r in res.items():
            x, t = r["risky"], r["tests"]
            print(f"  {n:<20} risky: {x['hits']:>3}/{x['positives']:<3} bugs  F1 {x['f1']:.3f}   "
                  f"tests: {t['hits']:>3}/{t['positives']:<3} F1 {t['f1']:.3f}")
    if a.json_out:
        with open(a.json_out, "w", encoding="utf-8") as fh:
            json.dump(everything, fh, indent=1)


if __name__ == "__main__":
    main()
