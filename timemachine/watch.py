"""Host side of the monitoring system: replay it through time, mirror its wiki, score its findings.

`watch()` starts one sandbox with the SystemMonitor turned on (Watcher, architecture, systemic
findings, Writer), moves it through the replay points and collects what it wrote. The sandbox never
sees the oracle; afterwards the host scores the systemic findings against what really happened:

For a finding open at T with scope S (files), it is a hit when a bug fix in (T, T+window] touches a
file of S. Random scopes of the same size would hit with probability 1-(1-p)^|S|, where p is the
share of the source files that existed at T and got a fix in the window. lift = hit rate / that
expectation; lift > 1 means the detector points at bug-prone places better than chance.
"""
import json
import os
import time
from collections import defaultdict

from .groundtruth import Oracle, DAY
from .ingest_git import TEST_RE, DOC_RE
from .gitutil import run_git
from .snapshot import commit_at


def _source_files_at(repo, T):
    try:
        sha = commit_at(repo, T)
    except ValueError:
        return set()
    names = run_git(repo, "ls-tree", "-r", "--name-only", sha).splitlines()
    return {p for p in names if not TEST_RE.search(p) and not DOC_RE.search(p)}


def _fixed_files(oracle, T, window_days):
    """{path: earliest fix ts} for source files touched by bug fixes in (T, T+window]."""
    out = {}
    for fx in oracle.fix_commits(T, T + window_days * DAY):
        for r in oracle.db.execute("SELECT path FROM commit_files WHERE sha=? AND is_test=0 AND is_doc=0", (fx["sha"],)):
            out[r[0]] = min(out.get(r[0], 1 << 62), fx["ts"])
    return out


def score_findings(oracle, repo, steps, window_days):
    """steps: [{"T", "open": [finding]}] -> per detector and overall scores."""
    agg = defaultdict(lambda: {"n": 0, "hits": 0, "expected": 0.0, "new_n": 0, "new_hits": 0, "new_expected": 0.0, "lead": []})
    cover = {"fixed_files": 0, "fixed_in_scope": 0, "universe": 0, "flagged": 0}
    per_step = []
    for st in steps:
        T = st["T"]
        if T + window_days * DAY > oracle.db.execute("SELECT MAX(ts) FROM commits").fetchone()[0]:
            continue                                   # the window runs past the data: not scored
        universe = _source_files_at(repo, T)
        fixed = {p: t for p, t in _fixed_files(oracle, T, window_days).items() if p in universe}
        if not universe:
            continue
        p = len(fixed) / len(universe)
        flagged = set()
        row = {"T": T, "fixed_files": len(fixed), "universe": len(universe), "base_rate": round(p, 4), "by_kind": {}}
        for f in st["open"]:
            scope = [x for x in f["scope"] if x in universe]
            if not scope:
                continue
            flagged |= set(scope)
            hit = [fixed[x] for x in scope if x in fixed]
            exp = 1 - (1 - p) ** len(scope)
            a = agg[f["kind"]]
            a["n"] += 1; a["hits"] += bool(hit); a["expected"] += exp
            if f["first_seen"] == T:
                a["new_n"] += 1; a["new_hits"] += bool(hit); a["new_expected"] += exp
            if hit:
                a["lead"].append((min(hit) - T) / DAY)
            k = row["by_kind"].setdefault(f["kind"], [0, 0])
            k[0] += 1; k[1] += bool(hit)
        cover["fixed_files"] += len(fixed)
        cover["fixed_in_scope"] += len(set(fixed) & flagged)
        cover["universe"] += len(universe)
        cover["flagged"] += len(flagged)
        per_step.append(row)
    kinds = {}
    for kind, a in sorted(agg.items()):
        rate = a["hits"] / a["n"] if a["n"] else None
        exp = a["expected"] / a["n"] if a["n"] else None
        lead = sorted(a["lead"])
        kinds[kind] = {"finding_steps": a["n"], "hit_rate": _r(rate), "expected_by_chance": _r(exp),
                       "lift": _r(rate / exp) if rate is not None and exp else None,
                       "new_findings": a["new_n"], "new_hit_rate": _r(a["new_hits"] / a["new_n"]) if a["new_n"] else None,
                       "new_lift": _r((a["new_hits"] / a["new_n"]) / (a["new_expected"] / a["new_n"])) if a["new_n"] and a["new_expected"] else None,
                       "median_lead_days": round(lead[len(lead) // 2], 1) if lead else None}
    overall = {"fixed_files_recall": _r(cover["fixed_in_scope"] / cover["fixed_files"]) if cover["fixed_files"] else None,
               "share_of_files_flagged": _r(cover["flagged"] / cover["universe"]) if cover["universe"] else None}
    if overall["fixed_files_recall"] is not None and overall["share_of_files_flagged"]:
        overall["lift"] = _r(overall["fixed_files_recall"] / overall["share_of_files_flagged"])
    return {"by_kind": kinds, "overall": overall, "steps": per_step}


def _r(x):
    return None if x is None else round(x, 3)


def watch(db_path, repo, replay_times, window_days=180, title="repository", wiki_dir=None, runtime="process",
          image=None, detail_days=365, on_step=None, sandbox_dir=None, llm=None, verify_top=0, lookback_days=30,
          verify_image=None):
    """verify_top: at each replay point, the Writer writes a test for this many of the riskiest recent
    commits (KB heuristic ranking) and the host runs it in a container (verify.py; needs Docker + an LLM)."""
    from .sandbox.host import SandboxHost
    t0 = time.perf_counter()
    oracle = Oracle(db_path, repo)
    steps, checks = [], []
    runner = None
    if verify_top:
        from .verify import TestRunner, ensure_verify_image, docker_ok, VERIFY_IMAGE
        if not docker_ok():
            raise RuntimeError("--verify-top needs Docker: start Docker Desktop (or the docker service) and retry")
        ensure_verify_image(verify_image or VERIFY_IMAGE)
        runner = TestRunner(repo, image=verify_image or VERIFY_IMAGE)
    system = {"title": title, "detail_days": detail_days}
    with SandboxHost(db_path, repo, "kb_heuristic", system=system, runtime=runtime, root=sandbox_dir, llm=llm,
                     **({"image": image} if image else {})) as h:
        for T in sorted(replay_times):
            t = time.perf_counter()
            info = h.advance(T, snapshot=True)
            s = info["system"]
            mirrored = h.wiki(wiki_dir) if wiki_dir else 0
            step = {"T": T, "events": info["new_events"], "code_sha": info.get("code_sha"), "new_records": s["new_records"],
                    "arch": s["arch"], "new_findings": s["findings"]["new"], "resolved": s["findings"]["resolved"],
                    "open": s["findings"]["open"], "writer": s["writer"], "wiki_pages_mirrored": mirrored,
                    "sandbox_seconds": s["seconds"], "step_seconds": round(time.perf_counter() - t, 2)}
            if runner is not None:
                from .verify import verify_commits
                cands = [r[0] for r in oracle.db.execute("SELECT sha FROM commits WHERE ts>=? AND ts<=? ORDER BY ts, sha",
                                                         (T - lookback_days * DAY, T))]
                top = [f.target for f in sorted(h.risky(cands), key=lambda f: -f.score)[:verify_top]] if cands else []
                rows = verify_commits(h, runner, oracle, repo, T, top, window_days)
                checks += rows
                step["verification"] = [{k: v for k, v in r.items() if k not in ("code", "output_at_T")} for r in rows]
            steps.append(step)
            if on_step:
                on_step(step)
        stats = h.system_stats()
        sandbox = {"pid": h.pid, "runtime": h.runtime, "container": h.container, "dir": h.root,
                   "host_requests": dict(h.stats)}
    scores = score_findings(oracle, repo, steps, window_days)
    writer_checks = [s["writer"]["check"] for s in steps]
    verification = None
    if runner is not None:
        from .verify import summarize as vsum
        verification = {**vsum(checks), "container_runs": runner.runs, "tests": checks,
                        "llm": llm.report() if llm else None}
    return {"steps": steps, "scores": scores, "system": stats, "sandbox": sandbox, "verification": verification,
            "writer_checks": {"steps": len(writer_checks), "passed": sum(c["ok"] for c in writer_checks),
                              "broken_links": sum(len(c["broken_links"]) for c in writer_checks),
                              "not_visible": sum(len(c["not_visible"]) for c in writer_checks),
                              "edge_failures": sum(len(c["edge_failures"]) for c in writer_checks)},
            "wall_seconds": round(time.perf_counter() - t0, 1)}


def save(res, path):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(res, f, indent=1, default=list)
