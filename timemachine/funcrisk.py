"""Function-level bug test: which recently changed FUNCTION will need a fix? Host side only, no LLM.

    python -m timemachine.funcrisk data/<slug> --from 2015-01-01 --to 2025-06-01 [--json out.json]

Ranking whole commits mostly measures commit size (docs/FUNCTION_RISK.md), so the unit here is one function changed
by one commit in (T - lookback, T]. Python source only; test and doc files are left out. Two labels, both from strict
fixes (Oracle labels="strict") that land in (T, T + window]:
- wrote:  the fix changes or deletes a line this commit wrote in this function (blame gives the original line, so the
          bug is placed in the exact function). Biased to large changes, like SZZ.
- fixed:  the fix changes this function at all, also by only adding lines (a missing check), whoever wrote the lines.

Facts use commits up to T only. Past fixes are recognised by their subject line, which is known when they land.
A method is judged on pairs from the same step: one function with the label, one without. `any size` uses every
pair; `same size` only pairs where both the changed lines and the function length are within 1.25x of each other.
The size model must then score about 0.5; if it does not, size is still leaking in. `skill` is the drop in log loss
when history is added to a size-only model fitted on the same closed windows. Intervals resample whole steps.
"""
import argparse
import ast
import json
import math
import os
import random
import re
import subprocess
import warnings
from collections import defaultdict

from .groundtruth import DAY, FIX_RE, NOT_A_FIX, Oracle
from .gitutil import SZZ_SKIP, run_git
from .kb.code import is_source
from .kb.learn import Logistic

L = math.log1p
HUNK_RE = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
BRANCH_RE = re.compile(r"^\s*(if|elif|else|for|while|except|try|with|case)\b|\b(and|or)\b")
SIZE = ("lines", "length")
ACTIVITY = ("func_changes", "func_recent")          # how busy the function is: busy code gets fixed more, buggy or not
HISTORY = ("func_changes", "func_fixes", "func_fix_share", "func_recent", "file_fix_density", "since_fix", "is_new",
           "branches", "untested_branches", "rewritten", "scatter", "author_new", "with_test")
LABELS = ("wrote", "fixed")


class Blobs:
    """File contents by `<commit>:<path>` through one long-lived `git cat-file --batch`."""

    def __init__(self, repo):
        self.p = subprocess.Popen(["git", "-C", repo, "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def get(self, spec):
        self.p.stdin.write((spec + "\n").encode())
        self.p.stdin.flush()
        head = self.p.stdout.readline().split()
        if len(head) != 3 or head[1] != b"blob":
            return None
        data = self.p.stdout.read(int(head[2]))
        self.p.stdout.read(1)
        return data.decode("utf-8", "replace")

    def close(self):
        self.p.stdin.close()
        self.p.wait()
        self.p.stdout.close()


def spans(source):
    """[(first line, last line, qualified name)] of every function, decorators included, outer ones first."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(source or "")
    except (SyntaxError, ValueError, RecursionError):
        return []
    out = []

    def walk(node, prefix):
        for n in ast.iter_child_nodes(node):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                first = min([n.lineno] + [d.lineno for d in n.decorator_list])
                out.append((first, n.end_lineno, prefix + n.name))
            elif isinstance(n, ast.ClassDef):
                walk(n, prefix + n.name + ".")
            else:
                walk(n, prefix)
    walk(tree, "")
    return out


def owner(sp, line):
    """The function a line belongs to (nested functions count as part of the outer one), or None."""
    return next((name for a, b, name in sp if a <= line <= b), None)


def parse_u0(diff):
    """{path: [(old start, old count, new start, new count, [added lines])]} from a -U0 --no-renames diff."""
    out, path, old = {}, None, None
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            path = old = None
        elif path is None and line.startswith("--- "):
            old = line[6:] if line.startswith("--- a/") else None
        elif path is None and line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else old
        elif line.startswith("@@") and path:
            a, b, c, d = HUNK_RE.match(line).groups()
            out.setdefault(path, []).append((int(a), int(b or 1), int(c), int(d or 1), []))
        elif line.startswith("+") and path and out.get(path):
            out[path][-1][4].append(line[1:])
    return out


def wanted(path):
    return path.endswith(".py") and is_source(path) and not SZZ_SKIP.search(path)


class History:
    """What every commit changed, function by function, in time order."""

    def __init__(self, oracle):
        self.o, self.repo = oracle, oracle.repo
        self.blobs = Blobs(self.repo)
        self._spans = {}
        self.commits = [dict(r) for r in oracle.db.execute("SELECT * FROM commits ORDER BY ts, sha")]
        self.has_test = {r[0] for r in oracle.db.execute("SELECT DISTINCT sha FROM commit_files WHERE is_test=1")}
        self.changes = {}                       # sha -> {(path, function): facts of this change}
        known = {c["sha"] for c in self.commits}
        log = run_git(self.repo, "log", "--all", "--no-merges", "--no-renames", "--no-color", "-U0", "-p",
                      "--format=%x01%H", "--", "*.py")
        for chunk in log.split("\x01")[1:]:
            sha, _, diff = chunk.partition("\n")
            if sha in known:
                self.changes[sha] = self._functions(sha, diff)

    def spans(self, rev, path):
        key = (rev, path)
        if key not in self._spans:
            self._spans[key] = spans(self.blobs.get(f"{rev}:{path}"))
        return self._spans[key]

    def _functions(self, sha, diff):
        out = {}
        for path, hunks in parse_u0(diff).items():
            if not wanted(path):
                continue
            new, old = self.spans(sha, path), self.spans(f"{sha}^", path)
            length = {n: b - a + 1 for a, b, n in new}
            before = {n for _, _, n in old}
            for a, na, b, nb, added in hunks:
                touched = [(owner(old, i), 0, "") for i in range(a, a + na)]
                seen = set()
                touched += [(owner(new, b + i), 1, text) for i, text in enumerate(added)]
                for name, plus, text in touched:
                    if not name or name not in length:          # module level, or the function was removed
                        continue
                    r = out.setdefault((path, name), {"lines": 0, "branches": 0, "length": length[name], "old": 0, "hunks": 0,
                                                      "is_new": name not in before})
                    r["lines"] += 1
                    r["old"] += not plus
                    r["hunks"] += name not in seen
                    seen.add(name)
                    r["branches"] += bool(plus and BRANCH_RE.search(text))
        return out

    def wrote(self, fix):
        """{(commit, path, function)}: whose lines, in which function, a fix changed (blame of the fix's parent)."""
        out = set()
        if not run_git(self.repo, "rev-list", "--parents", "-n", "1", fix).split()[1:]:
            return out
        for path, hunks in parse_u0(run_git(self.repo, "diff", "-U0", "--no-renames", f"{fix}^", fix, "--", "*.py")).items():
            ranges = [f"-L{a},{a + na - 1}" for a, na, *_ in hunks if na]
            if not ranges or not wanted(path):
                continue
            sha, where = None, []
            for line in run_git(self.repo, "blame", "-w", "--line-porcelain", *ranges, f"{fix}^", "--", path).splitlines():
                m = re.match(r"^([0-9a-f]{40}) (\d+) \d+", line)
                if m:
                    sha, n = m.group(1), int(m.group(2))
                elif line.startswith("filename "):
                    where.append((sha, line[9:], n))
            for s, p, n in where:
                name = owner(self.spans(s, p), n)
                if name:
                    out.add((s, p, name))
        return out


def examples(oracle, start, end, every=30, window=180):
    """One row per (step, commit, function): facts known at T, plus both labels."""
    h = History(oracle)
    try:
        fixes = [f for f in oracle.fix_commits(start, end + window * DAY) if f["sha"] in h.changes]
        wrote = {f["sha"]: h.wrote(f["sha"]) for f in fixes}
        past = defaultdict(list)                # function -> [(ts, is fix)]
        per_file, written, authors = defaultdict(int), defaultdict(int), defaultdict(int)
        rows, i, T = [], 0, start
        while T <= end:
            batch = []
            while i < len(h.commits) and h.commits[i]["ts"] <= T:
                c = h.commits[i]
                i += 1
                subject = (c["message"] or "").split("\n")[0]
                is_fix = bool(FIX_RE.search(subject)) and not NOT_A_FIX.search(subject)
                changed = h.changes.get(c["sha"], {})
                mechanical = bool(changed) and oracle._mechanical(c["sha"])
                if c["ts"] > T - every * DAY and not mechanical:
                    batch.append((c, changed, authors[c["author"]]))
                for (p, n), r in changed.items():
                    past[p, n].append((c["ts"], is_fix, c["sha"]))
                    written[p] += r["lines"]
                for p in {p for p, _ in changed}:
                    per_file[p] += is_fix
                authors[c["author"]] += 1
            later = [f for f in fixes if T < f["ts"] <= T + window * DAY]
            blamed = {k for f in later for k in wrote[f["sha"]]}
            fixed = {k for f in later for k in h.changes[f["sha"]]}
            for c, changed, prior in batch:
                for (p, n), r in changed.items():
                    old = [(t, x) for t, x, s in past[p, n] if s != c["sha"]]
                    nfix = sum(x for _, x in old)
                    rows.append({
                        "T": T, "sha": c["sha"], "path": p, "func": n,
                        "wrote": (c["sha"], p, n) in blamed, "fixed": (p, n) in fixed,
                        "lines": L(r["lines"]), "length": L(r["length"]), "func_changes": L(len(old)), "func_fixes": L(nfix),
                        "func_fix_share": nfix / (len(old) + 2),
                        "func_recent": L(sum(0.5 ** ((T - t) / (90 * DAY)) for t, _ in old)),
                        "file_fix_density": 1000 * per_file[p] / (written[p] + 200),
                        "since_fix": max((0.5 ** ((T - t) / (180 * DAY)) for t, x in old if x), default=0.0),
                        "is_new": float(r["is_new"]), "branches": r["branches"] / r["lines"],
                        "untested_branches": 0.0 if c["sha"] in h.has_test else r["branches"] / r["lines"],
                        "rewritten": r["old"] / r["lines"], "scatter": r["hunks"] / r["lines"],
                        "author_new": 1 / (1 + prior), "with_test": float(c["sha"] in h.has_test)})
            T += every * DAY
        return rows
    finally:
        h.blobs.close()


def walk_forward(rows, features, label, window=180, min_pos=10, l2=3.0):
    """Scores from a logistic regression fitted at every step on rows whose window has closed; None before that."""
    out, by = [None] * len(rows), defaultdict(list)
    for i, r in enumerate(rows):
        by[r["T"]].append(i)
    for T in sorted(by):
        train = [r for r in rows if r["T"] + window * DAY <= T]
        if min(sum(r[label] for r in train), sum(not r[label] for r in train)) < min_pos:
            continue
        m = Logistic(l2).fit([[r[f] for f in features] for r in train], [int(r[label]) for r in train])
        for i in by[T]:
            out[i] = m.predict([rows[i][f] for f in features])
    return out


def pairs(rows, scores, label, ratio=None):
    """{T: [wins, pairs]} over pairs of one labelled and one other function of the same step."""
    by, out = defaultdict(list), {}
    for r, s in zip(rows, scores):
        if s is not None:
            by[r["T"]].append((r, s))
    near = lambda a, b: all(abs(a[k] - b[k]) <= math.log(ratio) for k in SIZE)
    for T, rs in by.items():
        w = n = 0
        neg = [x for x in rs if not x[0][label]]
        for r, s in rs:
            if r[label]:
                for q, t in neg:
                    if q["path"] == r["path"] and q["func"] == r["func"] or ratio and not near(r, q):
                        continue
                    n += 1
                    w += 1.0 if s > t else 0.5 if s == t else 0.0
        if n:
            out[T] = (w, n)
    return out


def auc(by_step, draws=1000, seed=0):
    if not by_step:
        return None
    rng, items = random.Random(seed), list(by_step.values())
    rate = lambda xs: sum(w for w, _ in xs) / sum(n for _, n in xs)
    sims = sorted(rate([rng.choice(items) for _ in items]) for _ in range(draws))
    return {"auc": round(rate(items), 3), "ci95": [round(sims[int(.025 * draws)], 3), round(sims[int(.975 * draws)], 3)],
            "pairs": sum(n for _, n in items), "steps": len(items)}


def gain(a, b, draws=1000, seed=0):
    """AUC of b minus AUC of a on the same pairs, with a paired interval over steps."""
    ks = sorted(a.keys() & b.keys())
    if not ks:
        return None
    rng = random.Random(seed)

    def diff(sel):
        n = sum(a[k][1] for k in sel)
        return sum(b[k][0] - a[k][0] for k in sel) / n
    sims = sorted(diff([rng.choice(ks) for _ in ks]) for _ in range(draws))
    return {"gain": round(diff(ks), 3), "ci95": [round(sims[int(.025 * draws)], 3), round(sims[int(.975 * draws)], 3)]}


def skill(rows, base, better, label, draws=1000, seed=0):
    """How much `better` lowers the log loss of `base` (0 = nothing, negative = worse), with an interval over steps."""
    by = defaultdict(lambda: [0.0, 0.0])
    loss = lambda p, y: -math.log(min(1 - 1e-9, max(1e-9, p if y else 1 - p)))
    for r, a, b in zip(rows, base, better):
        if a is not None:
            by[r["T"]][0] += loss(a, r[label])
            by[r["T"]][1] += loss(b, r[label])
    if not by:
        return None
    rng, items = random.Random(seed), list(by.values())
    rate = lambda xs: 1 - sum(b for _, b in xs) / sum(a for a, _ in xs)
    sims = sorted(rate([rng.choice(items) for _ in items]) for _ in range(draws))
    return {"skill": round(rate(items), 3), "ci95": [round(sims[int(.025 * draws)], 3), round(sims[int(.975 * draws)], 3)]}


def caught(rows, scores, label, top=0.2):
    """(labelled functions among the top 20% of each step, labelled functions) over the scored steps."""
    by = defaultdict(list)
    for r, s in zip(rows, scores):
        if s is not None:
            by[r["T"]].append((s, r[label]))
    hit = sum(sum(y for _, y in sorted(v, key=lambda x: -x[0])[:max(1, int(len(v) * top))]) for v in by.values())
    return hit, sum(y for v in by.values() for _, y in v)


def report(rows, ratio=1.25, window=180, history=None):
    history = history or [f for f in HISTORY if len({r[f] for r in rows}) > 1]
    out = {"rows": len(rows), "labels": {}}
    for label in LABELS:
        size, full = walk_forward(rows, SIZE, label, window), walk_forward(rows, (*SIZE, *history), label, window)
        busy = walk_forward(rows, (*SIZE, *ACTIVITY), label, window)
        ready = [s is not None for s in size]               # every method on the same steps
        cols = {"changed lines": [r["lines"] for r in rows], "function length": [r["length"] for r in rows],
                "size model": size, "size + activity model": busy, "size + history model": full, **{f: [r[f] for r in rows] for f in history}}
        res = {"positives": sum(r[label] for r in rows), "methods": {}}
        kept = {}
        for n, s in cols.items():
            s = [x if ok else None for x, ok in zip(s, ready)]
            kept[n] = {q: pairs(rows, s, label, q) for q in (None, ratio)}
            hit, total = caught(rows, s, label)
            res["methods"][n] = {"any_size": auc(kept[n][None]), "same_size": auc(kept[n][ratio]), "caught": hit, "of": total}
        res["skill"] = {"activity over size": skill(rows, size, busy, label), "history over size": skill(rows, size, full, label),
                        "history over size + activity": skill(rows, busy, full, label)}
        res["history_gain"] = {k: gain(kept["size model"][q], kept["size + history model"][q])
                               for k, q in (("any_size", None), ("same_size", ratio))}
        out["labels"][label] = res
    return out


def render(rep):
    f = lambda x: "n/a" if x is None else f"{x['auc']:.2f} [{x['ci95'][0]:.2f}, {x['ci95'][1]:.2f}]"
    for label, r in rep["labels"].items():
        print(f"\nlabel '{label}': {r['positives']} of {rep['rows']} changed functions")
        print(f"  {'method':<22}{'top 20%':>10}  {'any size':<20}{'same size':<20}")
        for n, m in r["methods"].items():
            print(f"  {n:<22}{m['caught']:>5}/{m['of']:<4}  {f(m['any_size']):<20}{f(m['same_size']):<20}")
        print("  AUC gain of history over size:", r["history_gain"])
        print("  log-loss skill:", r["skill"])


def main(argv=None):
    from .cli import parse_date
    ap = argparse.ArgumentParser(prog="python -m timemachine.funcrisk")
    ap.add_argument("data_dir", help="data/<slug>, with tm.db and repo/")
    ap.add_argument("--from", dest="start", required=True)
    ap.add_argument("--to", dest="end", required=True)
    ap.add_argument("--every-days", type=int, default=30)
    ap.add_argument("--window-days", type=int, default=180)
    ap.add_argument("--json", dest="json_out")
    a = ap.parse_args(argv)
    oracle = Oracle(os.path.join(a.data_dir, "tm.db"), os.path.join(a.data_dir, "repo"), labels="strict")
    rows = examples(oracle, parse_date(a.start), parse_date(a.end), a.every_days, a.window_days)
    rep = report(rows, window=a.window_days)
    render(rep)
    if a.json_out:
        with open(a.json_out, "w", encoding="utf-8") as f:
            json.dump({"report": rep, "rows": rows}, f)


if __name__ == "__main__":
    main()
