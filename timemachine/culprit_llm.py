"""Does the knowledge base help Claude find the commit that caused a bug? Five versions, the same reports. Host side.

    python -m timemachine.culprit_llm data/yt-dlp__yt-dlp data/mesonbuild__meson ... --weights runs/culprit/result.json --max-cost 3

list      plain LLM: the subject of every commit of the year before the report, in one prompt
git       Claude searches git itself (messages, code, file history, one commit), several requests
git20     the 20 best commits of the best plain git search, with their changes; Claude puts them in order (control)
kb20      the same with the 20 best commits of the knowledge base (weights learned without this project)
kb+git    the 20 best of the knowledge base as a start, and Claude may search git as well
Everything shown was committed before the report. Commit names and links are removed from the reports. A version that
gives no usable answer counts as a miss.
"""
import argparse
import glob
import json
import math
import os
import pickle
import random
import re
import tempfile
import time
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor

from .culprit import CHECK_RE, GIT_ONLY, NOISE_RE, load, questions
from .gitutil import GitError, run_git
from .insight import compact_diff
from .kb.code import is_source
from .llm import LLMGateway

ARMS = ("list", "git", "git20", "kb20", "kb+git")
MODEL = "claude-haiku-5-5"
TURNS, REPLY, SHOWN = 7, 6000, 20
TASK = """A user reported a bug in an open-source project. One commit of the year before the report introduced it. Find that commit.
Think about which change could produce exactly this symptom: the feature, file, function or option it touched, and whether \
the timing fits the version in the report. A commit that only mentions the same words is not enough."""
FINAL = """
Answer with `best`: the 5 most likely commits, most likely first, by the ids as given, and `why`: at most 25 words on the first one."""
TOOLS = """
You may look things up before you answer. Fill `ask` with up to 4 lookups and leave `best` empty, or answer. Lookups:
- messages: commits whose message contains `text` (a word or phrase, any case)
- changed: commits that added or removed `text` in the code (exact)
- code: where the code at the time of the report contains `text`
- file: the latest commits of the file `text`
- show: message and changes of the commit `text`
You have 7 rounds in all. Answer as soon as you are reasonably sure; in the last round you must answer."""
IDS = {"type": "array", "items": {"type": "string"}}
RANKED = {"type": "object", "properties": {"best": IDS, "why": {"type": "string"}}, "required": ["best", "why"], "additionalProperties": False}
ASKING = {"type": "object", "properties": {"ask": {"type": "array", "items": {"type": "object", "properties": {
    "kind": {"type": "string", "enum": ["messages", "changed", "code", "file", "show"]}, "text": {"type": "string"}},
    "required": ["kind", "text"], "additionalProperties": False}}, "best": IDS, "why": {"type": "string"}},
    "required": ["ask", "best", "why"], "additionalProperties": False}


def report_text(q):
    body = NOISE_RE.sub(" ", CHECK_RE.sub(" ", q["body"] or ""))
    return f"REPORT ({time.strftime('%Y-%m-%d', time.gmtime(q['now']))}): {NOISE_RE.sub(' ', q['title'])}\n{re.sub(chr(10) + '{3,}', chr(10) * 2, body)[:5000]}"


class Git:
    """What Claude may look up: only commits of the main line that existed when the report was filed."""

    def __init__(self, repo, now):
        self.repo, self.now = repo, now
        self.rev = run_git(repo, "rev-list", "-1", f"--before={now}", "HEAD").strip()

    def _log(self, *args, tail=()):
        text = run_git(self.repo, "log", self.rev, "--no-merges", f"--since={self.now - 370 * 86400}", f"--before={self.now}", "-25",
                       "--date=short", "--format=%h %ad %s", "--abbrev=10", *args, *tail)
        return "\n".join(line[:160] for line in text.splitlines())

    def look(self, kind, text):
        text = (text or "").strip()
        if not text:
            return ""
        try:
            if kind == "messages":
                return self._log("-i", "-F", f"--grep={text}")
            if kind == "changed":
                return self._log(f"-S{text}")
            if kind == "file":
                return self._log(tail=("--", text if "/" in text else f"*{text}"))
            if kind == "code":
                got = run_git(self.repo, "grep", "-nIF", "-m3", "-e", text, self.rev).splitlines()
                return "\n".join(x.split(":", 1)[1][:200] for x in got[:30])
            sha = run_git(self.repo, "rev-parse", "--verify", "--quiet", f"{text}^{{commit}}").strip()
            if not re.fullmatch(r"[0-9a-f]{40}", sha):
                return ""
            run_git(self.repo, "merge-base", "--is-ancestor", sha, self.rev)       # fails for a commit from after the report
            return packet(self.repo, sha, sha[:10], 90)
        except GitError:
            return ""


def packet(repo, sha, label, lines=28):
    head, _, diff = run_git(repo, "show", "--no-color", "-U0", "--date=short", "--format=%ad %B%x03", sha).partition("\x03")
    body, left = compact_diff(diff, is_source, lines, 12)
    files = [x for x in run_git(repo, "show", "--format=", "--name-only", sha).split("\n") if x]
    return (f"[{label}] {re.sub(chr(10) + '+', chr(10), head.strip())[:500]}\nfiles: {', '.join(files[:10])}{' ...' if len(files) > 10 else ''}\n{body}"
            + (f"\n({left} more changed lines)" if left else ""))


def parse(resp):
    try:
        return json.loads((resp or {}).get("text") or "")
    except ValueError:
        return {}


def ask(arm, job, gate, effort="low"):
    """(ids of the commits named, requests made)"""
    q, repo, year, short = job["q"], job["repo"], job["year"], job["short"]
    text = report_text(q)
    if arm == "list":
        ids = {f"c{n}": s for n, (s, _, _) in enumerate(year, 1)}
        user = "COMMITS, oldest first:\n" + "\n".join(f"c{n} {day} {subject[:90]}" for n, (_, day, subject) in enumerate(year, 1)) + f"\n\n{text}"
        d = parse(gate.call({"system": TASK + FINAL, "user": user, "schema": RANKED, "effort": effort, "max_tokens": 3000, "tag": arm}))
        return [ids[x] for x in d.get("best", []) if x in ids], 1
    if arm in ("git20", "kb20"):
        ids = {f"c{n}": s for n, s in enumerate(short["git" if arm == "git20" else "kb"], 1)}
        user = text + "\n\nCOMMITS:\n" + "\n\n".join(packet(repo, s, i) for i, s in ids.items())
        d = parse(gate.call({"system": TASK + FINAL, "user": user, "schema": RANKED, "effort": effort, "max_tokens": 3000, "tag": arm}))
        return [ids[x] for x in d.get("best", []) if x in ids], 1
    git, turns = Git(repo, q["now"]), []
    start = ""
    if arm == "kb+git":
        names = {s: (day, subject) for s, day, subject in year}
        start = "\n\nThe project's knowledge base suggests these commits, most likely first. It is often right, not always:\n" + "\n".join(
            f"{s[:10]} {names[s][0]} {names[s][1][:120]}" for s in short["kb"])
    for n in range(TURNS):
        r = gate.call({"system": TASK + TOOLS + FINAL, "prefix": text + start, "user": "Look up what you need, or answer.", "turns": turns,
                       "schema": ASKING, "effort": effort, "max_tokens": 4000, "tag": arm})
        d = parse(r)
        if not r.get("content") or not d:
            return [], n + 1
        if d.get("best") and (not d.get("ask") or n == TURNS - 1) or not d.get("ask"):
            known = [s for s, _, _ in year]
            return [next((s for s in known if len(x) >= 7 and s.startswith(x)), None) for x in (b.strip().lower() for b in d.get("best", []))], n + 1
        reply = "\n\n".join(f"[{a.get('kind')}: {a.get('text')}]\n{(git.look(a.get('kind'), a.get('text')) or '(nothing found)')[:REPLY]}" for a in d["ask"][:4])
        turns = turns + [{"assistant": r["content"], "user": reply + ("\n\nThis was the last lookup. Answer now." if n == TURNS - 2 else "")}]
    return [], TURNS


def _prepare(job):
    file, q, weights = job
    with open(file, "rb") as f:
        p = pickle.load(f)
    facts = p.facts(q["title"], q["body"], q["now"])
    right = [s for s in q["culprits"] if p.at.get(s) in facts]
    if not right:
        return None
    order = lambda w: [p.shas[i] for i in sorted(facts, key=lambda i: (-sum(v * facts[i][k] for k, v in w.items()), i))[:SHOWN]]
    year = [(p.shas[i], time.strftime("%Y-%m-%d", time.gmtime(p.ts[i])), p.c[i]["message"].split("\n")[0]) for i in facts]
    return {"q": q, "repo": p.repo, "right": right, "year": year, "short": {"kb": order(weights), "git": order(GIT_ONLY[0])}}


def prepare(paths, weights):
    out = []
    with tempfile.TemporaryDirectory() as tmp, ProcessPoolExecutor(min(16, os.cpu_count() or 1)) as pool:
        for n, path in enumerate(paths):
            p, file = load(path, 1262304000, pool), os.path.join(tmp, f"{n}.pkl")
            qs = [q for q in questions(path, p) if q["kind"] == "report"]
            with open(file, "wb") as f:
                pickle.dump(p, f, protocol=5)
            out += [j for j in pool.map(_prepare, [(file, q, weights[p.name]["weights"]) for q in qs]) if j]
    return out


def compare(places, a, b, top=5, seed=0):
    """Share in the top 5 of a minus b, with a 95% interval and the exact sign test."""
    d = [(x <= top) - (y <= top) for x, y in zip(places[a], places[b])]
    rng, n = random.Random(seed), len(d)
    sims = sorted(sum(rng.choice(d) for _ in d) / n for _ in range(4000))
    up, down = d.count(1), d.count(-1)
    p = min(1.0, 2 * sum(math.comb(up + down, j) for j in range(min(up, down) + 1)) / 2 ** (up + down)) if up + down else 1.0
    return {"gain": sum(d) / n, "ci95": [sims[100], sims[3900]], "up": up, "down": down, "p": p}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m timemachine.culprit_llm")
    ap.add_argument("projects", nargs="+")
    ap.add_argument("--weights", required=True, help="result of `culprit test --json`: weights learned without each project")
    ap.add_argument("--arms", default=",".join(ARMS))
    ap.add_argument("--llm", choices=["live", "dry-run"], default="dry-run")
    ap.add_argument("--max-cost", type=float, default=1.0, help="dollars, over all versions")
    ap.add_argument("--effort", choices=["low", "medium", "high"], default="low", help="how much Claude thinks")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--cache", default="data/culprit_llm")
    ap.add_argument("--json", dest="json_out")
    a = ap.parse_args(argv)
    with open(a.weights, encoding="utf-8") as f:
        jobs = prepare(a.projects, json.load(f)["learned"])
    random.Random(0).shuffle(jobs)
    jobs, arms = jobs[:a.limit], a.arms.split(",")
    places, cost, usage, asked = {}, {}, {}, {}
    left = a.max_cost
    for arm in arms:
        gates = [LLMGateway(MODEL, f"{a.cache}_{w}.jsonl", None, a.llm, max_cost_usd=left / a.workers) for w in range(a.workers)]
        saved = {}                              # answers of earlier runs, whichever worker asked for them
        for file in glob.glob(f"{a.cache}_*.jsonl"):
            saved.update(LLMGateway(MODEL, file, None, "dry-run")._cache)
        for g in gates:
            g._cache.update(saved)

        def work(w):
            return [(i, *ask(arm, jobs[i], gates[w], a.effort)) for i in range(w, len(jobs), a.workers)]
        with ThreadPoolExecutor(a.workers) as pool:
            got = {i: (ids, n) for part in pool.map(work, range(a.workers)) for i, ids, n in part}
        places[arm] = [next((k for k, s in enumerate(got[i][0], 1) if s in j["right"]), 99) for i, j in enumerate(jobs)]
        asked[arm] = sum(n for _, n in got.values()) / len(jobs)
        cost[arm] = sum(g.cost_usd() for g in gates)
        left -= cost[arm]
        total = Counter()
        for g in gates:
            total.update(g.usage)
            total.update({f"n_{k}": v for k, v in g.calls.items() if k in ("api_calls", "dry_run", "errors", "cost_cap_skipped", "response_cache_hits", "refusals")})
        usage[arm] = dict(total)
        if missing := total["n_dry_run"] + total["n_errors"] + total["n_cost_cap_skipped"]:
            print(f"{arm}: {missing} requests got no answer (dry run, error or cost cap) and count as misses: do not read its scores as results")
        print(f"{arm}: done, ${cost[arm]:.3f}, {usage[arm]}", [e for g in gates for e in g.errors][:2], flush=True)
    for name, key in (("(git search, no LLM)", "git"), ("(knowledge base, no LLM)", "kb")):
        places[name] = [next((k for k, s in enumerate(j["short"][key], 1) if s in j["right"]), 99) for j in jobs]
    print(f"\n{len(jobs)} real reports, median {sorted(len(j['year']) for j in jobs)[len(jobs) // 2]} commits each, {MODEL}, effort {a.effort}")
    for m, r in places.items():
        print(f"  {m:<26} first {sum(x == 1 for x in r) / len(r):4.0%}  top5 {sum(x <= 5 for x in r) / len(r):4.0%}"
              + (f"  ${1000 * cost[m] / len(jobs):.2f} per 1,000 reports, {asked[m]:.1f} requests each" if m in cost else ""))
    pairs = [(x, y) for x, y in (("kb20", "git20"), ("kb20", "list"), ("kb20", "git"), ("kb+git", "git"), ("kb20", "(knowledge base, no LLM)")) if x in places and y in places]
    diff = {f"{x} - {y}": compare(places, x, y) for x, y in pairs}
    for k, v in diff.items():
        print(f"  top5 {k}: {v['gain']:+.1%} [{v['ci95'][0]:+.1%}, {v['ci95'][1]:+.1%}]  +{v['up']}/-{v['down']}  p={v['p']:.3f}")
    print(f"total ${sum(cost.values()):.3f}")
    if a.json_out:
        with open(a.json_out, "w", encoding="utf-8") as f:
            json.dump({"places": places, "cost": cost, "usage": usage, "requests": asked, "differences": diff,
                       "reports": [{"project": j["q"]["repo"], "now": j["q"]["now"], "seen": j["q"]["seen"]} for j in jobs]}, f, indent=1)


if __name__ == "__main__":
    main()
