"""Pooled (micro) scoring. Host side only.

The per-step macro average in evaluate.summarize skips steps that have no positives and weights every step the
same, so wrong flags in quiet steps cost nothing and tiny steps count as much as big ones. That inflates precision
(python-on-whales: 0.51 reported vs ~0.10 pooled). Pooled scoring adds up every step that had candidates:

    precision = hits / flagged          recall = hits / positives
    base_rate = positives / candidates  random = hits a uniformly random flagger of the same size expects
    lift      = precision / random precision

A step is a tuple (hits, flagged, positives, pool, positives_in_pool): `pool` is the number of items the flags were
chosen from, `positives_in_pool` how many of the positives the predictor could have flagged at all (Output 2 only
considers commits that touch code but no tests, while the oracle's positives can include others). Recall divides by
all positives; the random baseline draws from the pool, so it uses positives_in_pool. None = not logged.
"""


def pool_step(flagged, positives, pool, in_pool=None):
    """One scored step. pool: size of the set the flags were drawn from; in_pool: positives inside it
    (default: all of them, right for Output 1 where every candidate can be flagged)."""
    return (len(set(flagged) & set(positives)), len(flagged), len(positives), pool,
            len(positives) if in_pool is None else in_pool)


def pooled(steps):
    """Aggregate pool_step tuples over ALL steps with candidates (positive or not). None if there are none."""
    if not steps:
        return None
    hits = sum(s[0] for s in steps)
    flagged = sum(s[1] for s in steps)
    pos = sum(s[2] for s in steps)
    steps = [s if len(s) > 4 else s + (s[2],) for s in steps]
    known = all(s[3] is not None and s[4] is not None for s in steps)   # not logged (old runs): no random expectation
    pool = sum(s[3] or 0 for s in steps)
    pool_pos = sum(s[4] or 0 for s in steps)
    exp = sum(s[1] * s[4] / s[3] for s in steps if s[3] and s[4] is not None)   # random flagger of the same size
    p = hits / flagged if flagged else 0.0
    r = hits / pos if pos else 0.0
    rp = exp / flagged if flagged else 0.0
    return {"precision": round(p, 3), "recall": round(r, 3), "f1": round(2 * p * r / (p + r), 3) if p + r else 0.0,
            "hits": hits, "flagged": flagged, "positives": pos, "candidates": pool, "steps": len(steps),
            "steps_with_positives": sum(1 for s in steps if s[2]),
            "base_rate": round(pool_pos / pool, 3) if known and pool else None,
            "random_precision": round(rp, 3) if known else None,
            "random_recall": round(exp / pos, 3) if known and pos else None,
            "lift": round(p / rp, 2) if known and rp else None}


def pooled_from_steps(steps, name, key):
    """Rescore a saved run's per-step log (`--json` output) for one predictor. key: 'risky' or 'tests'.
    Needs the step fields positives_<key>, candidates and by_predictor[name][key] (flagged items). Runs saved before
    `tests_pool` was logged have no pool size for Output 2, so its random baseline and lift are None there."""
    flag = {"risky": "bug_fixed_at", "tests": "covered_at"}[key]
    out = []
    for st in steps:
        p = (st.get("by_predictor") or {}).get(name)
        if not p or not st.get("candidates"):
            continue
        fl = p[key]
        pool = st["candidates"] if key == "risky" else p.get("tests_pool")
        in_pool = None if key == "risky" else p.get("tests_pool_pos")        # missing in runs saved before this field
        out.append((sum(1 for f in fl if f[flag]), len(fl), st.get("positives_" + key, 0), pool,
                    st.get("positives_" + key, 0) if key == "risky" else in_pool))
    return pooled(out)


def _f(v, unit=""):
    return "n/a" if v is None else (f"{v:.3f}" if not unit else f"{v}{unit}")


def main(argv=None):
    """python -m timemachine.metrics run.json [...] [--after YYYY-MM-DD]: pooled rescore of saved --json runs
    (any run that has per-step logs), every predictor in the file, Outputs 1 and 2."""
    import argparse
    import json
    from datetime import datetime, timezone
    ap = argparse.ArgumentParser(prog="python -m timemachine.metrics")
    ap.add_argument("files", nargs="+")
    ap.add_argument("--after", default=None, help="YYYY-MM-DD: only score replay points at or after this date")
    a = ap.parse_args(argv)
    after = int(datetime.fromisoformat(a.after).replace(tzinfo=timezone.utc).timestamp()) if a.after else 0
    for f in a.files:
        res = json.load(open(f, encoding="utf-8"))
        steps = [s for s in res.get("steps") or [] if s["T"] >= after]
        print(f"\n{f}")
        if not steps:
            print("  no per-step log in this file (cannot rescore; rerun, or use the budget curve from `tm coverage`)")
            continue
        names = [r["predictor"] for r in res["results"]]
        for key, label in (("risky", "Out 1 risky change"), ("tests", "Out 2 missing tests")):
            print(f"  {label}   (pooled over every replay point with candidates)")
            print(f"    {'predictor':<20}{'precision':>10}{'recall':>8}{'F1':>7}{'hits/flagged':>14}{'positives':>10}{'base rate':>10}{'random P':>9}{'lift':>7}  macro P (as reported)")
            for n in names:
                x = pooled_from_steps(steps, n, key)
                if not x:
                    continue
                macro = next(r for r in res["results"] if r["predictor"] == n)["output1_risky_change" if key == "risky" else "output2_missing_tests"]["precision"]
                print(f"    {n:<20}{x['precision']:>10.3f}{x['recall']:>8.3f}{x['f1']:>7.3f}{str(x['hits']) + '/' + str(x['flagged']):>14}"
                      f"{x['positives']:>10}{_f(x['base_rate']):>10}{_f(x['random_precision']):>9}{_f(x['lift'], 'x'):>7}  {macro}")


if __name__ == "__main__":
    main()
