"""Bug coverage: which bugs does the system catch, which does it miss, and which can it not see at all.

Runs on the host after a replay (it needs the oracle). For every replay point T:
- every bug fix in (T, T+window] is traced back with SZZ to the commits that introduced the bug;
- a fix with no introducer (it only adds lines) is "untraceable": no commit can be blamed;
- an introducer older than the lookback window was never a candidate at T: "out of reach" for a
  commit-level warning at T (the systemic findings and the wiki are the only place it can show up);
- every reachable bug is classified by the fix commit (crash, compatibility, regression, ...) and we
  count, per predictor, whether it was among the flagged commits.
The token / recall curve answers "how many bugs would we catch if Claude reviewed the top x% of the
heuristic ranking": recall@x from the full rankings, tokens = reviewed commits x measured (or estimated)
tokens per reviewed commit.
"""
import math
import re
from collections import Counter, defaultdict

from .groundtruth import DAY
from .system.watcher import path_kind

CATEGORIES = [
    ("security", r"secur|cve|vulnerab|inject|xss|csrf|saniti[sz]|escape"),
    ("concurrency", r"thread|race|deadlock|concurren|\basync|await|\block"),
    ("performance", r"\bslow|perf\b|performance|memory|leak|speed|timeout|hang"),
    ("compatibility", r"python ?[23]\.|py3|py2|compat|deprecat|windows|macos|linux|platform|unicode|encod|version|support for"),
    ("crash/exception", r"crash|exception|error|traceback|raise|typeerror|keyerror|attributeerror|valueerror|indexerror|\bnone\b|fail"),
    ("regression", r"regression|revert|broke|broken"),
    ("types/annotations", r"typ(e|ing) (hint|annotation)|annotation|mypy|pyright|typing"),
    ("docs/typo", r"typo|\bdocs?\b|documentation|spelling|docstring"),
    ("build/packaging", r"\bbuild|packag|setup\.py|install|depend|requirement|\bci\b|release|wheel|pyproject"),
]
CAT_RE = [(n, re.compile(p, re.I)) for n, p in CATEGORIES]


def classify(oracle, fix) -> str:
    kinds = {path_kind(r[0]) for r in oracle.db.execute("SELECT path FROM commit_files WHERE sha=?", (fix["sha"],))}
    if kinds and kinds <= {"doc"}:
        return "docs/typo"
    if kinds and kinds <= {"dep", "ci", "config"}:
        return "build/packaging"
    if kinds and kinds <= {"test", "doc"}:
        return "tests only"
    msg = fix["message"]
    for name, rx in CAT_RE:
        if rx.search(msg.split("\n")[0]):
            return name
    for name, rx in CAT_RE:
        if rx.search(msg):
            return name
    return "logic (other)"


def bug_coverage(db_path, repo, res, window_days=180, lookback_days=30, top_frac=0.2, budgets=(0.05, 0.1, 0.2, 0.3, 0.5, 0.75, 1.0),
                 tokens_per_commit=None, examples=12, watch_steps=None, szz="basic"):
    """watch_steps: the steps of a `tm watch` run on the same repo. Then, for fixes of bugs that no
    commit-level warning could reach (introduced before the lookback), we also count how many touched a
    file that an open systemic finding pointed at, at the latest watch step <= T."""
    from .groundtruth import Oracle
    oracle = Oracle(db_path, repo, szz=szz)
    preds = sorted({n for s in res["steps"] for n in s.get("by_predictor", {})})
    by_cat = defaultdict(lambda: {"bugs": 0, **{p: 0 for p in preds}})
    reach = Counter()
    curve = {p: Counter() for p in preds}
    reviewed = Counter()
    missed = []
    positives = 0
    for st in res["steps"]:
        if "buggy" not in st or "ranking" not in next(iter(st["by_predictor"].values()), {}):
            continue
        T, buggy = st["T"], st["buggy"]
        cand_lo = T - lookback_days * DAY
        fixes = oracle.fix_commits(T, T + window_days * DAY)
        first_fix = {}
        scope = _scope_at(watch_steps, T)
        for fx in sorted(fixes, key=lambda r: r["ts"]):
            intro = oracle.introducers(fx["sha"])
            reach["fixes"] += 1
            if not intro:
                reach["untraceable_fixes"] += 1
                continue
            for s in intro:
                first_fix.setdefault(s, fx)
            if scope is not None:
                ts_ = [r[0] for r in oracle.db.execute(f"SELECT ts FROM commits WHERE sha IN ({','.join('?' * len(intro))})", list(intro))]
                if ts_ and max(ts_) < cand_lo:              # only old introducers: out of reach at T
                    files = {r[0] for r in oracle.db.execute("SELECT path FROM commit_files WHERE sha=?", (fx["sha"],))
                             if path_kind(r[0]) == "code"}
                    if files:
                        reach["old_bug_fixes"] += 1
                        reach["old_bug_fixes_in_finding_scope"] += bool(files & scope)
        for s, fx in first_fix.items():
            row = oracle.db.execute("SELECT ts FROM commits WHERE sha=?", (s,)).fetchone()
            if row is None:
                reach["introducer_not_in_store"] += 1      # e.g. a merge commit: ingest keeps no merges
            elif row[0] > T:
                reach["introduced_after_T"] += 1           # bug introduced and fixed inside the window
            elif row[0] < cand_lo:
                reach["introduced_before_lookback"] += 1   # older than the candidate window at T
            else:
                reach["reachable"] += 1
        n = st["candidates"]
        for p in preds:
            ranking = st["by_predictor"][p]["ranking"]
            pos = {s: i for i, s in enumerate(ranking)}
            for b in budgets:
                k = math.ceil(b * n)
                curve[p][b] += sum(1 for s in buggy if pos.get(s, n) < k)
                if p == preds[0]:
                    reviewed[b] += k
        positives += len(buggy)
        for s in buggy:
            fx = first_fix.get(s)
            cat = classify(oracle, fx) if fx else "unknown"
            by_cat[cat]["bugs"] += 1
            caught = {}
            for p in preds:
                caught[p] = s in set(st["by_predictor"][p]["ranking"][: st.get("n_top", math.ceil(top_frac * n))])
                by_cat[cat][p] += caught[p]
            if not any(caught.values()) and len(missed) < examples * 4:
                intro = oracle.db.execute("SELECT message FROM commits WHERE sha=?", (s,)).fetchone()
                missed.append({"T": T, "sha": s[:10], "category": cat, "commit": (intro[0] if intro else "").split("\n")[0][:100],
                               "fixed_by": fx["message"].split("\n")[0][:100] if fx else None,
                               "rank": {p: st["by_predictor"][p]["ranking"].index(s) + 1 if s in st["by_predictor"][p]["ranking"] else None
                                        for p in preds}, "candidates": n})
    tpc = tokens_per_commit or _tokens_per_commit(res) or 350
    cats = {c: {"bugs": v["bugs"], **{p: {"caught": v[p], "recall": round(v[p] / v["bugs"], 3) if v["bugs"] else None} for p in preds}}
            for c, v in sorted(by_cat.items(), key=lambda kv: -kv[1]["bugs"])}
    total_intro = sum(reach[k] for k in ("reachable", "introduced_before_lookback", "introduced_after_T", "introducer_not_in_store"))
    return {
        "positives": positives,
        "by_category": cats,
        "reach": {**dict(reach), "introducers": total_intro,
                  "share_reachable": round(reach["reachable"] / total_intro, 3) if total_intro else None},
        "budget_curve": {"tokens_per_reviewed_commit": tpc,
                         "points": [{"review_share": b, "commits_reviewed": reviewed[b], "est_tokens": reviewed[b] * tpc,
                                     **{p: round(curve[p][b] / positives, 3) if positives else None for p in preds}} for b in budgets]},
        "missed_by_all": sorted(missed, key=lambda m: m["T"])[:examples],
    }


def _scope_at(watch_steps, T):
    if not watch_steps:
        return None
    prior = [s for s in watch_steps if s["T"] <= T]
    if not prior:
        return set()
    return {p for f in prior[-1]["open"] for p in f["scope"]}


def _tokens_per_commit(res):
    """Measured prompt size per commit Claude reviewed, from claude_insight's sandbox stats (chars / 4)."""
    for r in res.get("results", []):
        st = (r.get("sandbox") or {}).get("predictor_stats") or {}
        if st.get("commits_sent") and st.get("prompt_chars"):
            return int(st["prompt_chars"] / 4 / st["commits_sent"])
    return None


def render(cov) -> str:
    preds = [k for k in next(iter(cov["by_category"].values()), {}) if k != "bugs"]
    out = [f"bugs in candidate windows: {cov['positives']}", "", "recall by bug type (flagged in the top share at T):",
           f"  {'type':<20}{'bugs':>6}  " + "  ".join(f"{p[:18]:>18}" for p in preds)]
    for c, v in cov["by_category"].items():
        out.append(f"  {c:<20}{v['bugs']:>6}  " + "  ".join(f"{str(v[p]['caught']) + ' (' + str(v[p]['recall']) + ')':>18}" for p in preds))
    r = cov["reach"]
    out += ["", "what a commit-level warning at T can reach:",
            f"  fixes in the windows: {r.get('fixes', 0)}, untraceable (no blamed line): {r.get('untraceable_fixes', 0)}",
            f"  bug-introducing commits: {r['introducers']}: reachable {r.get('reachable', 0)}, older than the lookback "
            f"{r.get('introduced_before_lookback', 0)}, introduced after T {r.get('introduced_after_T', 0)}, "
            f"not in store {r.get('introducer_not_in_store', 0)} (share reachable {r['share_reachable']})",
            *([f"  fixes of out-of-reach bugs that touched a file an open systemic finding pointed at: "
               f"{r.get('old_bug_fixes_in_finding_scope', 0)} of {r['old_bug_fixes']}"] if r.get("old_bug_fixes") else []),
            "", f"review budget vs recall (tokens/commit {cov['budget_curve']['tokens_per_reviewed_commit']}):",
            f"  {'share':>6} {'commits':>8} {'~tokens':>9}  " + "  ".join(f"{p[:18]:>18}" for p in preds)]
    for pt in cov["budget_curve"]["points"]:
        out.append(f"  {pt['review_share']:>6} {pt['commits_reviewed']:>8} {pt['est_tokens']:>9}  " + "  ".join(f"{str(pt[p]):>18}" for p in preds))
    if cov["missed_by_all"]:
        out += ["", "missed by every predictor (examples):"]
        out += [f"  [{m['category']}] {m['sha']} {m['commit'][:70]}  <- fixed by: {(m['fixed_by'] or '')[:60]}  ranks {m['rank']}/{m['candidates']}"
                for m in cov["missed_by_all"]]
    return "\n".join(out)
