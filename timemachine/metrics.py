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

Same-size ranking (Output 1). SZZ labels favour big commits: the more lines a commit writes, the more lines a
later fix can blame on it. So a predictor that only notices size looks good. `same_size` takes size out: among
(buggy, clean) pairs of the same replay point whose code changes are within SIZE_RATIO of each other, how often
does the buggy one get the higher score? 0.5 = coin flip. `any_size` is the same without the size limit.
"""
import random

SIZE_RATIO = 2.0
BOOTSTRAP = 1000
MIN_BUGS_FOR_CI = 5


def code_sizes(db, shas):
    """{sha: code lines changed} for the commits that touch code (no test or doc files); db = the full store."""
    out = {}
    for sha in shas:
        n, lines = db.execute("SELECT COUNT(*), SUM(IFNULL(added,0)+IFNULL(deleted,0)) FROM commit_files "
                              "WHERE sha=? AND is_test=0 AND is_doc=0", (sha,)).fetchone()
        if n:
            out[sha] = lines
    return out


def _wins(steps, ratio):
    """{buggy sha: [wins, pairs]} over the clean commits of the same step at most `ratio` times bigger or smaller."""
    out = {}
    for scores, buggy, sizes in steps:
        clean = [s for s in scores if s in sizes and s not in buggy]
        for b in buggy:
            if b not in scores or b not in sizes:
                continue
            for c in clean:
                lo, hi = sorted((sizes[b] + 1, sizes[c] + 1))
                if ratio is not None and hi > ratio * lo:
                    continue
                w = out.setdefault(b, [0.0, 0])
                w[0] += 1.0 if scores[b] > scores[c] else 0.5 if scores[b] == scores[c] else 0.0
                w[1] += 1
    return out


def _rate(pairs):
    n = sum(p[1] for p in pairs)
    return sum(p[0] for p in pairs) / n if n else None


def same_size(steps, ratio=SIZE_RATIO):
    """steps: [(scores {sha: score}, buggy shas, sizes {sha: code lines})], one per replay point.
    The 95% interval resamples buggy commits (pairs that share one are not independent). None without any pair."""
    near = list(_wins(steps, ratio).values())
    if not near:
        return None
    ci = None
    if len(near) >= MIN_BUGS_FOR_CI:
        rng = random.Random(0)
        boot = sorted(_rate(rng.choices(near, k=len(near))) for _ in range(BOOTSTRAP))
        ci = [round(boot[int(0.025 * BOOTSTRAP)], 3), round(boot[int(0.975 * BOOTSTRAP) - 1], 3)]
    return {"score": round(_rate(near), 3), "ci95": ci, "bugs": len(near), "pairs": sum(p[1] for p in near),
            "any_size": round(_rate(list(_wins(steps, None).values())), 3), "ratio": ratio}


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


def _sizes(st, db):
    """Code sizes of a saved step's candidates: logged with the run, or read from the store. None if neither."""
    if st.get("sizes") is not None:
        return st["sizes"]
    rank = _ranking(st)
    if db is None or not rank:
        return None
    when = {s: (db.execute("SELECT ts FROM commits WHERE sha=?", (s,)).fetchone() or (0,))[0] for s in rank}
    return code_sizes(db, sorted(rank, key=lambda s: (when[s], s)))     # in the replay's order, so ties fall the same way


def _ranking(st, name=None):
    """Every candidate of a saved step, best first, as `name` (or any predictor) ranked them."""
    by = st.get("by_predictor") or {}
    p = by.get(name) if name else next((x for x in by.values() if x.get("ranking")), None)
    return (p or {}).get("ranking")


def _descending(shas):
    return {s: -i for i, s in enumerate(shas)}      # a saved ranking has no scores: position stands in for them


def saved_size_report(steps, names, db=None, reported=None):
    """Same-size scores of a saved run, plus what flagging by size alone would have caught in it.
    reported: {name: same_size result the run computed itself}; used as is. Otherwise the score is rebuilt from the
    saved ranking, which has no scores: tied commits are split by position instead of counting half (name + "*").
    -> (rows [(name, same_size result)], pooled Output 1 result of largest_change or None)"""
    reported = reported or {}
    usable = [(st, z) for st in steps if st.get("buggy") is not None and _ranking(st) and (z := _sizes(st, db)) is not None]
    if not usable:
        return [], None
    rows = []
    for n in names:
        if reported.get(n):
            rows.append((n, reported[n]))
            continue
        ss = [(_descending(_ranking(st, n)), set(st["buggy"]), z) for st, z in usable if _ranking(st, n)]
        if ss:
            rows.append((n + "*", same_size(ss)))
    if "largest_change" in names:
        return rows, None
    by_size = [({s: z.get(s, -1) for s in [*z, *(x for x in _ranking(st) if x not in z)]}, set(st["buggy"]), z) for st, z in usable]
    pool = []
    for (scores, buggy, _), (st, _) in zip(by_size, usable):
        top = sorted(scores, key=lambda s: -scores[s])[:st["n_top"]]
        pool.append(pool_step(top, buggy, len(scores)))
    return [("largest_change (added)", same_size(by_size))] + rows, pooled(pool)


def _f(v, unit=""):
    return "n/a" if v is None else (f"{v:.3f}" if not unit else f"{v}{unit}")


def main(argv=None):
    """python -m timemachine.metrics run.json [...] [--after YYYY-MM-DD] [--db tm.db]: pooled rescore of saved
    --json runs (any run that has per-step logs), every predictor in the file, Outputs 1 and 2. Same-size scores
    need commit sizes: newer runs log them, for older ones pass the repo's store with --db."""
    import argparse
    import json
    from datetime import datetime, timezone
    ap = argparse.ArgumentParser(prog="python -m timemachine.metrics")
    ap.add_argument("files", nargs="+")
    ap.add_argument("--after", default=None, help="YYYY-MM-DD: only score replay points at or after this date")
    ap.add_argument("--db", default=None, help="the repo's tm.db: commit sizes for runs saved before they were logged")
    a = ap.parse_args(argv)
    db = None
    if a.db:
        import os
        import sqlite3
        db = sqlite3.connect(f"file:{os.path.abspath(a.db)}?mode=ro", uri=True)
    after = int(datetime.fromisoformat(a.after).replace(tzinfo=timezone.utc).timestamp()) if a.after else 0
    for f in a.files:
        res = json.load(open(f, encoding="utf-8"))
        steps = [s for s in res.get("steps") or [] if s["T"] >= after]
        print(f"\n{f}")
        if not steps:
            print("  no per-step log in this file (cannot rescore; rerun, or use the budget curve from `tm coverage`)")
            continue
        names = [r["predictor"] for r in res["results"]]
        whole = not a.after                 # a run's own score covers every step; --after needs a rescore
        own = {r["predictor"]: r["output1_risky_change"].get("same_size") for r in res["results"]} if whole else {}
        size_rows, size_pooled = saved_size_report(steps, names, db, own)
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
            if key == "risky" and size_pooled:
                x = size_pooled
                print(f"    {'largest_change (added)':<20}{x['precision']:>10.3f}{x['recall']:>8.3f}{x['f1']:>7.3f}{str(x['hits']) + '/' + str(x['flagged']):>14}"
                      f"{x['positives']:>10}{_f(x['base_rate']):>10}{_f(x['random_precision']):>9}{_f(x['lift'], 'x'):>7}  -")
        if size_rows:
            print(f"  Out 1 same-size ranking   (how often a buggy commit outranks a clean one within {SIZE_RATIO:g}x its size; 0.5 = coin flip)")
            print(f"    {'predictor':<20}{'any size':>10}{'same size':>11}{'95% interval':>16}{'bugs':>7}{'pairs':>8}")
            for n, x in size_rows:
                if x:
                    ci = f"{x['ci95'][0]:.2f}-{x['ci95'][1]:.2f}" if x["ci95"] else "n/a"
                    print(f"    {n:<20}{x['any_size']:>10.3f}{x['score']:>11.3f}{ci:>16}{x['bugs']:>7}{x['pairs']:>8}")
            if any(n.endswith("*") for n, _ in size_rows):
                print("    * rebuilt from the saved ranking: tied scores are split by position, so it can differ a little")
        else:
            print("  Out 1 same-size ranking: no commit sizes in this file; pass the repo's store with --db data/<slug>/tm.db")


if __name__ == "__main__":
    main()
