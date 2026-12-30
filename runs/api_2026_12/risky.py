"""Does Haiku add to kb_bugs, and what do our token savings save in dollars? Uses the named-bug benchmark.

    python runs/api_2026_12/risky.py            # prices it, no calls
    python runs/api_2026_12/risky.py --live     # needs ANTHROPIC_API_KEY

Months are drawn at random among those with a bug (seed 0). kb_bugs is scored with weights learned without the project.
packed: 20 commits per request, changed code lines only, cut at 40 lines, short answers (our way)
plain:  one request per commit with its whole diff, cut at 60,000 characters (plain LLM),
"""
import argparse, json, math, random, re, sys
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
sys.path.insert(0, ".")
from timemachine.bugbench import compare
from timemachine.gitutil import run_git
from timemachine.heuristics import KBBugs, mean_ranks
from timemachine.insight import compact_diff
from timemachine.kb.code import is_source
from timemachine.learnbugs import load
from timemachine.llm import LLMGateway

P = [("data/django__django", "2020-01-01", "2025-07-01"), ("data/gentoo__portage", "2011-01-01", "2025-12-01"),
     ("data/mesonbuild__meson", "2018-01-01", "2025-12-01"), ("data/yt-dlp__yt-dlp", "2021-01-01", "2025-12-01"),
     ("data/qutebrowser__qutebrowser", "2014-01-01", "2025-12-01")]
SYSTEM = """You review commits of an open-source project. For every commit give `risk` (0-100): how likely it is that this commit \
introduced a bug that a later commit has to repair. Judge the changed code: wrong conditions, missed cases, changed defaults, \
broken callers, platform differences. Do not simply rate long changes high. Use the whole range and make the scores rank the commits."""
ONE = {"type": "object", "properties": {"id": {"type": "string"}, "risk": {"type": "integer"}}, "required": ["id", "risk"], "additionalProperties": False}
MANY = {"type": "object", "properties": {"commits": {"type": "array", "items": ONE}}, "required": ["commits"], "additionalProperties": False}
WORKERS = 8


def packet(repo, sha, label):
    head, _, diff = run_git(repo, "show", "--no-color", "-U0", "--format=%B%x03", sha).partition("\x03")
    head = re.sub(r"\b[0-9a-f]{7,40}\b", "", head.strip())[:400]
    body, left = compact_diff(diff, is_source, 40, 14)
    return f"[{label}] {head}\n{body}" + (f"\n({left} more changed lines)" if left else "")


def whole(repo, sha, label):
    return f"[{label}] " + run_git(repo, "show", "--no-color", "--format=%B", sha)[:60_000]


def run(jobs, mode, cap, name):
    """jobs: [(repo, [shas])] -> {sha: risk}; one gateway per worker, the cap shared between them"""
    gates = [LLMGateway("claude-haiku-5-5", f"data/risky_{name}_{w}.jsonl", None, mode, max_cost_usd=cap / WORKERS) for w in range(WORKERS)]

    def work(w):
        out = {}
        for repo, shas in jobs[w::WORKERS]:
            ids = {f"c{i}": s for i, s in enumerate(shas, 1)}
            show = packet if name == "packed" else whole
            user = "\n\n".join(show(repo, s, i) for i, s in ids.items())
            r = gates[w].call({"system": SYSTEM, "user": user, "schema": MANY, "effort": "low", "max_tokens": 4000, "tag": name})
            try:
                out.update({ids[x["id"].strip("[]")]: x["risk"] for x in json.loads(r["text"])["commits"] if x["id"].strip("[]") in ids})
            except (TypeError, ValueError, KeyError):
                pass
        return out
    with ThreadPoolExecutor(WORKERS) as pool:
        got = {k: v for part in pool.map(work, range(WORKERS)) for k, v in part.items()}
    use = Counter()
    for g in gates:
        use.update(g.usage); use.update({f"n_{k}": v for k, v in g.calls.items() if k in ("api_calls", "errors", "cost_cap_skipped", "refusals")})
    return got, sum(g.cost_usd() for g in gates), dict(use)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true"); ap.add_argument("--months", type=int, default=60); ap.add_argument("--plain-months", type=int, default=6)
    ap.add_argument("--cap", type=float, default=1.0); ap.add_argument("--plain-cap", type=float, default=0.6)
    a = ap.parse_args()
    with ProcessPoolExecutor(14) as pool:
        rows = load(P, pool)
    W = json.load(open("runs/bugbench/learnbugs.json"))["weights"]
    repo = {p.split("/")[1]: p + "/repo" for p, *_ in P}
    by = defaultdict(list)
    for r in rows:
        r["kb_bugs"] = KBBugs.score(r["ranks"], W[r["repo"]]); by[r["group"]].append(r)
    rng = random.Random(0)
    months = sorted(g for g, rs in by.items() if any(r["bug"] for r in rs) and 20 <= len(rs) <= 250)
    rng.shuffle(months); months = months[:a.months]
    pick = lambda ms, size: [(repo[by[g][0]["repo"]], [r["sha"] for r in by[g]][i:i + size]) for g in ms for i in range(0, len(by[g]), size)]
    mode = "live" if a.live else "dry-run"
    n = sum(len(by[g]) for g in months); m = sum(len(by[g]) for g in months[:a.plain_months])
    print(f"{len(months)} months, {n} commits, {sum(r['bug'] for g in months for r in by[g])} bugs; plain on {m} commits", flush=True)
    packed, cost, use = run(pick(months, 20), mode, a.cap, "packed")
    print(f"packed: ${cost:.3f}, {use}, answered {len(packed)}", flush=True)
    plain, cost2, use2 = run(pick(months[:a.plain_months], 1), mode, a.plain_cap, "plain")
    print(f"plain:  ${cost2:.3f}, {use2}, answered {len(plain)}", flush=True)
    if not a.live:
        return
    def judge(ms, got, label):
        ms = [g for g in ms if all(r["sha"] in got for r in by[g])]                 # a month counts only when it is complete
        out = []
        for g in ms:
            rs = by[g]; h = mean_ranks([got[r["sha"]] for r in rs]); k = mean_ranks([r["kb_bugs"] for r in rs])
            out += [{**{x: r[x] for x in ("group", "bug", "lines", "size", "kb_heuristic", "kb_bugs")}, "haiku": x + 1e-6 * y, "haiku+kb_bugs": x + y} for r, x, y in zip(rs, h, k)]
        ms_ = ("size", "kb_heuristic", "kb_bugs", "haiku", "haiku+kb_bugs"); c = compare(out, ms_)
        print(f"\n{label}: {len(ms)} complete months, {len(out)} commits, {c['size']['bugs']} bugs")
        for x in ms_:
            print(f"  {x:<14} caught {c[x]['caught']:>3}  AUC {c[x]['any_size']['auc']:.3f}  same size {(c[x]['same_size'] or {'auc': float('nan')})['auc']:.3f}")
        for x, y in (("haiku+kb_bugs", "kb_bugs"), ("haiku", "kb_bugs"), ("haiku", "size")):
            print(f"  {x} vs {y}:", {k: (v["gain"], v["ci95"]) for k, v in c[x]["against"][y].items() if v})
        return c
    res = {"packed": judge(months, packed, "our packets"), "plain": judge(months[:a.plain_months], plain, "plain LLM"),
           "packed on the plain months": judge(months[:a.plain_months], packed, "our packets, same months as plain")}
    print(f"\ncost per 1,000 commits: packed ${1000 * cost / max(1, len(packed)):.3f}, plain ${1000 * cost2 / max(1, len(plain)):.3f}")
    json.dump({"cost": {"packed": cost, "plain": cost2}, "usage": {"packed": use, "plain": use2}, "answered": {"packed": len(packed), "plain": len(plain)},
               "months": months, "result": res}, open("runs/api_2026_12/risky.json", "w"), indent=1)


if __name__ == "__main__":
    main()
