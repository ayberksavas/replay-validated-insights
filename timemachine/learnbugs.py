"""Learn what a bug-introducing commit looks like from several projects, and test on the one left out. Host side, no LLM.

    python -m timemachine.learnbugs data/django__django:2020-01-01:2025-07-01 data/gentoo__portage:2011-01-01:2025-12-01 ...
        [--write]    # refit on all of them and store the weights kb_bugs uses

Labels are `named` (docs/GROUND_TRUTH.md): a later commit message says which commit was at fault. For each project the
model is fitted on the others only, then ranks that project's commits within each 30 days as they land (bugbench.py).
"""
import argparse
import json
import math
import os
import random
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor

from .bugbench import METHODS, compare, score_at_landing
from .gitutil import run_git
from .groundtruth import Oracle
from .heuristics import KBBugs
from .kb.change_facts import change_facts
from .kb.learn import _sig, _solve

FREE = ("lines", "size_curve")          # the starting point: every other fact has to earn its weight


def commit_facts(job):
    repo, shas = job
    mark = "\x01\x02\x01"               # the same diff the sandbox gets from view.diff()
    text = run_git(repo, "show", "--no-color", "-U3", f"--format=%x01%x02%x01%H%x02%B%x03", *shas)
    out = {}
    for part in text.split(mark)[1:]:
        head, _, diff = part.partition("\x03")
        sha, _, message = head.partition("\x02")
        out[sha] = change_facts(message.strip(), diff)
    return out


def _project(job):
    from .cli import parse_date
    path, start, end = job
    o = Oracle(os.path.join(path, "tm.db"), os.path.join(path, "repo"), labels="named")
    rows = score_at_landing(o, parse_date(start), parse_date(end))
    name = os.path.basename(os.path.normpath(path))
    return [{**r, "repo": name, "group": f"{name}:{r['group']}"} for r in rows], o.repo


def load(specs, pool):
    rows, jobs = [], []
    for rs, repo in pool.map(_project, specs):
        rows += rs
        shas = [r["sha"] for r in rs]
        jobs += [(repo, shas[i:i + 400]) for i in range(0, len(shas), 400)]
    facts = {}
    for got in pool.map(commit_facts, jobs):
        facts.update(got)
    months = defaultdict(dict)
    for r in rows:
        months[r["group"]][r["sha"]] = {"lines": r["lines"], **facts[r["sha"]]}
    ranked = {(g, s): x for g, m in months.items() for s, x in KBBugs.ranks(m).items()}
    for r in rows:
        r["ranks"] = ranked[r["group"], r["sha"]]
    return rows


def sample(rows, per_bug=12, seed=0):
    """Every bug and, for each, up to `per_bug` other commits of the same month: only the order in a month matters."""
    rng, by, out = random.Random(seed), defaultdict(list), []
    for r in rows:
        by[r["group"]].append(r)
    for g in sorted(by):
        bugs, rest = [r for r in by[g] if r["bug"]], [r for r in by[g] if not r["bug"]]
        if bugs and rest:
            out += bugs + rng.sample(rest, min(len(rest), per_bug * len(bugs)))
    return out


def fit(rows, l2=10.0, iters=8, per_bug=12, free=FREE):
    """Logistic regression where size is nearly free, other facts are pulled to 0, and each project counts the same."""
    rows = sample(rows, per_bug)
    names, count = list(rows[0]["ranks"]), defaultdict(int)
    for r in rows:
        count[r["repo"]] += 1
    k = len(names)
    X = [[r["ranks"][n] for n in names] + [1.0] for r in rows]
    weight = [math.sqrt(len(rows) / len(count) / count[r["repo"]]) for r in rows]
    pull, w = [1.0 if n in free else l2 for n in names] + [0.0], [0.0] * (k + 1)
    for _ in range(iters):
        g = [p * a for p, a in zip(pull, w)]
        h = [[0.0] * (k + 1) for _ in w]
        for i in range(k + 1):
            h[i][i] = pull[i] + 1e-9
        for x, r, q in zip(X, rows, weight):
            p = _sig(sum(a * b for a, b in zip(x, w)))
            d, s = (p - r["bug"]) * q, p * (1 - p) * q
            for i, xi in enumerate(x):
                if xi:
                    g[i] += d * xi
                    hi, sx = h[i], s * xi
                    for j in range(i, k + 1):
                        hi[j] += sx * x[j]
        for i in range(k + 1):
            for j in range(i):
                h[i][j] = h[j][i]
        step = _solve(h, g)
        w = [a - b for a, b in zip(w, step)]
        if max(map(abs, step)) < 1e-4:
            break
    return {n: round(a, 3) for n, a in zip(names, w)}


def _held_out(job):
    rows, repo = job
    return repo, fit([r for r in rows if r["repo"] != repo])


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m timemachine.learnbugs")
    ap.add_argument("projects", nargs="+", help="data/<slug>:<from>:<to>")
    ap.add_argument("--write", action="store_true", help="refit on every project and store the weights for kb_bugs")
    ap.add_argument("--json", dest="json_out")
    a = ap.parse_args(argv)
    specs = [tuple(p.rsplit(":", 2)) for p in a.projects]
    with ProcessPoolExecutor(min(16, os.cpu_count() or 1)) as pool:
        rows = load(specs, pool)
        repos = sorted({r["repo"] for r in rows})
        slim = [{k: r[k] for k in ("repo", "group", "bug", "ranks")} for r in rows]
        final = pool.submit(fit, slim) if a.write else None
        weights = dict(pool.map(_held_out, [(slim, p) for p in repos])) if len(repos) > 1 else {}
        final = final.result() if final else None
    if weights:
        for r in rows:
            r["kb_bugs"] = KBBugs.score(r["ranks"], weights[r["repo"]])
        methods = (*METHODS, "kb_bugs")
        out = {name: compare([r for r in rows if name in ("all", r["repo"])], methods) for name in ("all", *repos)}
        print("each project scored by a model fitted on the others")
        for name, res in out.items():
            print(f"{name}: {res['size']['bugs']} bugs")
            for m in methods:
                x = res[m]
                print(f"  {m:<13} caught {x['caught']:>4}  AUC {x['any_size']['auc']:.3f}  same size {x['same_size']['auc']:.3f}")
        for o in ("size", "kb_heuristic"):
            print(f"all, kb_bugs vs {o}:", {k: (v["gain"], v["ci95"]) for k, v in out["all"]["kb_bugs"]["against"][o].items()})
        if a.json_out:
            with open(a.json_out, "w", encoding="utf-8") as f:
                json.dump({"result": out, "weights": weights}, f, indent=1)
    if final:
        path = os.path.join(os.path.dirname(__file__), "kb", "bug_weights.py")
        body = "".join(f'    "{k}": {v},\n' for k, v in sorted(final.items(), key=lambda x: -abs(x[1])))
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write('"""Written by `python -m timemachine.learnbugs ... --write`. Do not edit by hand.\n\nFitted on '
                    f'{sum(r["bug"] for r in rows)} named bugs in: {", ".join(repos)}."""\nWEIGHTS = {{\n{body}}}\n')
        print("wrote", path)


if __name__ == "__main__":
    main()
