"""Which past commit caused this bug? Host side, no LLM. The answer is in the history, not in the current code.

    python -m timemachine.culprit test data/a data/b ...        # learn on the other projects, test on each
    python -m timemachine.culprit find data/yt-dlp__yt-dlp "report text" [--at 2024-05-01]

A question is a bug report (or, to learn from, the title of a later fix) and a moment; the candidates are the commits
that changed code in the year before it. Truth: a later fix names the commit at fault (NAMED_RE). Only commits, code
and tags from before the report are read. Commit names and links inside a report are removed.
Reports: data/<slug>/culprit_reports.json, a list of {fix, ts, issue_ts, culprits, title, body, seen}.
"""
import argparse
import json
import math
import os
import pickle
import random
import re
import sqlite3
import tempfile
import time
from array import array
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor

from .gitutil import GitError, run_git
from .groundtruth import DAY, NAMED_RE
from .kb.bm25 import tokenize
from .kb.change_facts import change_facts
from .kb.code import is_source
from .learnbugs import fit

YEAR = 365 * DAY
MARK = "\x01\x02\x01"
NOISE_RE = re.compile(r"https?://\S+|\b(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b|#\d+")
CHECK_RE = re.compile(r"^\s*[-*] \[[ xX]\].*$|<!--.*?-->", re.M | re.S)
NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{3,}")
FILE_RE = re.compile(r"[\w./\\-]+\.(?:py|sh|js|c|h|build)\b")
VERSION_RE = re.compile(r"\bv?(\d+(?:\.\d+){1,3}(?:rc\d+)?)\b")
NOT_CODE = [f":(exclude,icase){x}" for x in ("*test*", "doc/*", "docs/*", "*.md", "*.rst", "*.txt", "*.po", "*.asciidoc", "*.lock", "*.min.*")]
SKIP = {"fix", "fixed", "fixes", "regression", "bug", "bugfix", "refs"}
SHAPE = ("message_length", "hunks", "branches", "test_lines", "rewritten")
TEXT = ("msg", "code", "path", "search")
GIT_ONLY = {"title_search": 1.0, "title_msg": 1.0, "recent": 0.3}, {"all_search": 1.0, "all_msg": 1.0, "recent": 0.3}


def _parse(job):
    repo, shas = job
    out = {}
    text = run_git(repo, "show", "--no-color", "-U0", f"--format=%x01%x02%x01%H%x02%ct%x02%B%x03", *shas)
    for part in text.split(MARK)[1:]:
        head, _, diff = part.partition("\x03")
        sha, ts, message = head.split("\x02", 2)
        paths, names, words = set(), set(), []
        for line in diff.split("\n"):
            if line.startswith("diff --git "):
                paths.add(line.rsplit(" b/", 1)[-1])
            elif line.startswith("@@"):
                names |= set(NAME_RE.findall(line.rsplit("@@", 1)[-1]))
            elif line[:1] in ("+", "-") and not line.startswith(("+++", "---")):
                words.append(line[1:])
        code = [p for p in paths if is_source(p)]
        if code:
            body = "\n".join(words)[:60_000]
            names |= set(re.findall(r"\bdef\s+(\w{4,})", body))
            out[sha] = {"ts": int(ts), "message": message.strip(), "paths": code, "names": names - {"class", "async", "self"},
                        "code": sorted(set(tokenize(body))), "facts": change_facts(message, diff)}
    return out


class Index:
    """Postings over commits in time order, so that any one-year window can be searched without rebuilding."""

    def __init__(self, docs):
        self.post, self.size = defaultdict(list), [len(d) for d in docs]
        for i, d in enumerate(docs):
            for w, n in Counter(d).items():
                self.post[w].append((i, n))
        self.mean = sum(self.size) / max(1, len(self.size))

    def search(self, words, lo, hi):
        out = Counter()
        for w in sorted(set(words)):
            ps = self.post.get(w, ())
            ps = ps[bisect_left(ps, (lo, 0)):bisect_left(ps, (hi, 0))]
            if ps:
                idf = math.log(1 + (hi - lo - len(ps) + 0.5) / (len(ps) + 0.5))
                for i, n in ps:
                    out[i] += idf * n * 2.5 / (n + 1.5 * (0.25 + 0.75 * self.size[i] / self.mean))
        return out

    def rare(self, words, lo, hi, k=20):
        """The k words found in the fewest commits of the window; a word found in none comes last."""
        n = lambda w: bisect_left(self.post.get(w, ()), (hi, 0)) - bisect_left(self.post.get(w, ()), (lo, 0))
        return sorted(set(words), key=lambda w: (n(w) or 10 ** 9, w))[:k]


class Project:
    def __init__(self, path, commits):
        self.name, self.repo = os.path.basename(os.path.normpath(path)), os.path.join(path, "repo")
        self.shas = sorted(commits, key=lambda s: (commits[s]["ts"], s))
        self.c = [commits[s] for s in self.shas]
        self.ts = [c["ts"] for c in self.c]
        self.at = {s: i for i, s in enumerate(self.shas)}
        self.msg = Index([tokenize(c["message"][:1500]) for c in self.c])
        self.code = Index([c["code"] for c in self.c])
        self.path = Index([tokenize(" ".join(c["paths"]).replace("_", " ")) for c in self.c])
        self.tags = []                          # (time, version) of every release
        for line in run_git(self.repo, "for-each-ref", "refs/tags", "--format=%(creatordate:unix) %(refname:short)").splitlines():
            t, _, tag = line.partition(" ")
            m = VERSION_RE.search(tag)
            if t and m:
                self.tags.append((int(t), m.group(1)))
        self.tags.sort()

    def _search_code(self, words, rev):
        """{word: files of the code at `rev` that hold it}; test and doc folders are not searched."""
        if not words:
            return {}
        try:
            text = run_git(self.repo, "grep", "-oIiwF", *(x for w in words for x in ("-e", w)), rev, "--", ".", *NOT_CODE)
        except GitError:                        # git grep fails when nothing matches
            return {}
        where = defaultdict(set)
        for line in set(text.split("\n")):
            left, _, word = line.rpartition(":")
            if ":" in left:
                where[word.lower()].add(left.split(":", 1)[1])
        return where

    def _release(self, text, now):
        """(time of the release the reporter runs, time of the one before it), or None."""
        known = [(t, v) for t, v in self.tags if t <= now]
        said = set(VERSION_RE.findall(text))
        hits = [i for i, (_, v) in enumerate(known) if v in said and v.count(".") >= 1]
        return (known[hits[-1]][0], known[hits[-1] - 1][0] if hits[-1] else 0) if hits else None

    def facts(self, title, body, now, rev=None):
        """{commit index: {fact: 0..1}} for the commits of the year before `now`."""
        lo, hi = bisect_left(self.ts, now - YEAR), bisect_right(self.ts, now)
        if lo >= hi:
            return {}
        raw = f"{title}\n{CHECK_RE.sub(' ', body or '')[:6000]}"
        rev = rev or run_git(self.repo, "rev-list", "-1", f"--before={now}", "HEAD").strip()
        got, texts = {}, {label: [w for w in tokenize(NOISE_RE.sub(" ", text)) if w not in SKIP and len(w) > 2]
                          for label, text in (("title", title), ("all", raw))}
        rare = {label: self.code.rare(words, lo, hi) for label, words in texts.items()}
        where = self._search_code(sorted({w for ws in rare.values() for w in ws}), rev)
        for label, words in texts.items():
            files = Counter()                   # the more and the rarer the words a file holds, the better
            for w in rare[label]:
                for f in where.get(w, ()):
                    files[f] += 1 / math.log(2 + len(where[w]))
            got[label] = {"msg": self.msg.search(words, lo, hi), "code": self.code.search(words, lo, hi),
                          "path": self.path.search(words, lo, hi),
                          "search": {i: max(files.get(p, 0) for p in self.c[i]["paths"]) for i in range(lo, hi)}}
        names = {n for n in NAME_RE.findall(NOISE_RE.sub(" ", raw)) if "_" in n or n != n.lower() and n != n.capitalize()}
        files = {f.replace("\\", "/").rsplit("/", 1)[-1] for f in FILE_RE.findall(raw)}
        release = self._release(raw, now)
        out = {}
        for i in range(lo, hi):
            c = self.c[i]
            out[i] = {"recent": 0.5 ** ((now - c["ts"]) / (120 * DAY)), "fresh": 0.5 ** ((now - c["ts"]) / (14 * DAY)),
                      "names_function": float(bool(names & c["names"])),
                      "names_file": float(any(p.rsplit("/", 1)[-1] in files for p in c["paths"])),
                      "in_release": 0.0 if not release else float(release[1] < c["ts"] <= release[0]),
                      "after_release": 0.0 if not release else float(c["ts"] > release[0])}
        for label, kinds in got.items():
            for kind, score in kinds.items():
                top = max(score.values(), default=0) or 1.0
                for i in out:
                    out[i][f"{label}_{kind}"] = score.get(i, 0.0) / top
        for i, f in out.items():
            f["agree"] = f["title_msg"] * f["title_code"]
            f["agree_all"] = f["all_msg"] * f["all_code"]
        size = {i: self.c[i]["facts"]["added"] + self.c[i]["facts"]["deleted"] for i in out}
        for name, values in (("lines", size), *((k, {i: self.c[i]["facts"][k] for i in out}) for k in SHAPE)):
            order = sorted(values.values())
            for i, v in values.items():
                out[i][name] = (bisect_left(order, v) + bisect_right(order, v)) / 2 / len(order)
        return out


def load(path, since=946684800, pool=None):       # 2000-01-01: git does not read 0 as a date
    repo = os.path.join(path, "repo")
    shas = run_git(repo, "rev-list", "--no-merges", f"--since={since}", "HEAD").split()
    jobs, commits = [(repo, shas[i:i + 300]) for i in range(0, len(shas), 300)], {}
    for part in (pool.map if pool else map)(_parse, jobs):
        commits.update(part)
    return Project(path, commits)


def questions(path, project, limit=150, seed=1):
    """[{kind, title, body, now, rev, culprits, seen}] of one project: fix titles, and bug reports if there are any."""
    db = sqlite3.connect(os.path.join(path, "tm.db"))
    short = defaultdict(list)
    for s in project.shas:
        short[s[:7]].append(s)
    titles = []
    for sha, ts, message in db.execute("SELECT sha, ts, message FROM commits ORDER BY ts, sha"):
        found = set()
        for m in NAMED_RE.finditer((message or "").replace("\n", " ")):
            hit = [s for s in short[m.group(1)[:7].lower()] if s.startswith(m.group(1).lower())]
            if len(hit) == 1 and 0 < ts - project.ts[project.at[hit[0]]] <= YEAR:
                found.add(hit[0])
        title = NOISE_RE.sub(" ", (message or "").split("\n")[0])
        if found and len({w for w in tokenize(title) if w not in SKIP}) >= 3:
            titles.append({"kind": "title", "title": title, "body": "", "now": ts - 1, "rev": f"{sha}^", "culprits": sorted(found), "seen": True})
    out = random.Random(seed).sample(titles, min(limit, len(titles)))
    reports = os.path.join(path, "culprit_reports.json")
    if os.path.exists(reports):
        once = {}                           # a report closed by several fixes is in the file once per fix, but is one question
        with open(reports, encoding="utf-8") as f:
            for r in json.load(f):
                q = once.setdefault((r["issue_ts"], r["title"]), {"kind": "report", "title": r["title"], "body": r["body"],
                                    "now": r["issue_ts"], "rev": None, "culprits": [], "seen": False})
                q["culprits"] = sorted({*q["culprits"], *r["culprits"]})
                q["seen"] = q["seen"] or r["seen"]
        out += once.values()
    return [{**q, "repo": project.name} for q in out]


_LOADED = {}                                # the project a worker process holds (loaded once, not sent with every job)


def _answer(job):
    file, qs = job
    if file not in _LOADED:
        _LOADED.clear()
        with open(file, "rb") as f:
            _LOADED[file] = pickle.load(f)
    project, out = _LOADED[file], []
    for q in qs:
        try:
            facts = project.facts(q["title"], q["body"], q["now"], q["rev"])
        except GitError:                        # e.g. the fix is a root commit
            continue
        right = {project.at[s] for s in q["culprits"] if s in project.at} & facts.keys()
        if right:                               # else the commit is newer than the report, or older than a year
            out.append({"repo": q["repo"], "kind": q["kind"], "seen": q["seen"], "now": q["now"],
                        "right": [n for n, i in enumerate(facts) if i in right],
                        "facts": {k: array("f", (f[k] for f in facts.values())) for k in next(iter(facts.values()))}})
    return out


def collect(paths, limit=150):
    out = []
    with tempfile.TemporaryDirectory() as tmp, ProcessPoolExecutor(min(16, os.cpu_count() or 1)) as pool:
        for n, path in enumerate(paths):
            p, file = load(path, 1262304000, pool), os.path.join(tmp, f"{n}.pkl")
            with open(file, "wb") as f:
                pickle.dump(p, f, protocol=5)
            qs = questions(path, p, limit)
            for part in pool.map(_answer, [(file, qs[i:i + 12]) for i in range(0, len(qs), 12)]):
                out += part
    return out


def scores(q, weights):
    """The score of every candidate of a question."""
    out = [0.0] * len(next(iter(q["facts"].values())))
    for name, w in weights.items():
        if w:
            out = [a + w * x for a, x in zip(out, q["facts"][name])]
    return out


def rank(q, weights):
    """Place of the best-placed right commit (1 = first); ties count against us."""
    s, right = scores(q, weights), set(q["right"])
    best = max(s[i] for i in right)
    return 1 + sum(x >= best for i, x in enumerate(s) if i not in right)


def learn(qs, facts, l2=10.0, wrong=60, seed=0):
    """Weights from questions: the right commit against random other ones. Not against look-alikes: wrong commits picked
    for their matching words would teach the model to distrust words."""
    rng, rows = random.Random(seed), []
    for n, q in enumerate(qs):
        right = set(q["right"])
        rest = [i for i in range(len(q["facts"]["recent"])) if i not in right]
        for i in [*right, *rng.sample(rest, min(len(rest), wrong))]:
            rows.append({"repo": f"{q['repo']}:{q['kind']}", "group": n, "bug": i in right, "ranks": {k: q["facts"][k][i] for k in facts}})
    return fit(rows, l2, per_bug=10 ** 6, free=())


# ---- learning on other projects, testing on one ----
WORDS = [f"{a}_{b}" for a in ("title", "all") for b in TEXT]
SETS = {"text": WORDS + ["agree", "agree_all"], "text+time": WORDS + ["agree", "agree_all", "recent", "fresh", "lines"]}
SETS["everything"] = SETS["text+time"] + ["names_function", "names_file", "in_release", "after_release", *SHAPE]
CONFIGS = [(name, l2) for name in SETS for l2 in (1.0, 5.0, 25.0)]


def quality(qs, weights):
    """Mean of 1 / place: smoother than counting hits, so it is what the choices are made on."""
    return sum(1 / rank(q, weights) for q in qs) / max(1, len(qs))


def _fit_job(job):
    file, out_repos, name, l2, places = job
    if file not in _LOADED:
        _LOADED.clear()
        with open(file, "rb") as f:
            _LOADED[file] = pickle.load(f)
    qs = [q for q in _LOADED[file] if q["repo"] != out_repos[0]]        # the tested project is gone from here on
    w = learn([q for q in qs if q["repo"] not in out_repos], SETS[name], l2)
    if not places:
        return out_repos, name, l2, w, None
    inner = [q for q in qs if q["repo"] == out_repos[-1]]
    kinds = [k for k in ("title", "report") if any(q["kind"] == k for q in inner)]
    return out_repos, name, l2, w, sum(quality([q for q in inner if q["kind"] == k], w) for k in kinds) / len(kinds)


def held_out(qs, pool):
    """{project: (weights learned without it, the choice made without it)}"""
    repos = sorted({q["repo"] for q in qs})
    with tempfile.TemporaryDirectory() as tmp:
        file = os.path.join(tmp, "questions.pkl")
        with open(file, "wb") as f:
            pickle.dump(qs, f, protocol=5)
        good = defaultdict(float)
        for (p, _), n, l2, _, g in pool.map(_fit_job, [(file, (p, o), n, l2, True) for p in repos for o in repos if o != p for n, l2 in CONFIGS]):
            good[p, n, l2] += g
        choice = {p: max(CONFIGS, key=lambda c: good[p, *c]) for p in repos}
        done = list(pool.map(_fit_job, [(file, (p,), *choice[p], False) for p in repos]))
    return {r[0]: (w, (n, l2)) for r, n, l2, w, _ in done}


def methods(weights):
    git_title, git_all = GIT_ONLY
    return {"newest first": {"recent": 1.0}, "git: messages": {"all_msg": 1.0, "recent": 1e-6}, "git: code search + log": git_all,
            "git: same, title only": git_title, "KB by hand": {"all_msg": 1.0, "all_code": 1.0, "recent": 0.3, "lines": 0.3}, "KB learned": weights}


def table(qs, learned):
    out = defaultdict(list)
    for q in qs:
        for name, w in methods(learned[q["repo"]][0]).items():
            out[name].append(rank(q, w))
    return out


def show(label, places, top=5):
    n = len(next(iter(places.values())))
    print(f"\n{label}: {n} questions")
    for name, r in places.items():
        print(f"  {name:<24}" + "  ".join(f"top{k} {sum(x <= k for x in r) / n:4.0%}" for k in (1, 5, 10, 20)))
    new = places["KB learned"]
    for name in ("git: code search + log", "git: same, title only"):
        old = places[name]
        up, down = sum(a <= top < b for a, b in zip(new, old)), sum(b <= top < a for a, b in zip(new, old))
        m = up + down
        p = min(1.0, 2 * sum(math.comb(m, j) for j in range(min(up, down) + 1)) / 2 ** m) if m else 1.0
        print(f"  top{top}, KB learned against '{name}': +{up} / -{down}, sign test p = {p:.3f}")


def main(argv=None):
    from .cli import parse_date
    ap = argparse.ArgumentParser(prog="python -m timemachine.culprit")
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("test", help="learn on the other projects, test on each")
    t.add_argument("projects", nargs="+", help="data/<slug>")
    t.add_argument("--titles", type=int, default=150, help="fix titles per project (default 150)")
    t.add_argument("--json", dest="json_out")
    t.add_argument("--write", action="store_true", help="learn on every project and store the weights for `find`")
    f = sub.add_parser("find", help="the commits most likely to have caused a reported bug")
    f.add_argument("project")
    f.add_argument("report", help="the text of the report, or @file")
    f.add_argument("--at", help="when it was reported (default: now)")
    f.add_argument("--top", type=int, default=5)
    a = ap.parse_args(argv)
    store = os.path.join(os.path.dirname(__file__), "culprit_weights.json")
    if a.cmd == "find":
        text = open(a.report[1:], encoding="utf-8").read() if a.report.startswith("@") else a.report
        now = parse_date(a.at) if a.at else int(time.time())
        with ProcessPoolExecutor(min(16, os.cpu_count() or 1)) as pool:
            p = load(a.project, now - YEAR - 30 * DAY, pool)
        with open(store, encoding="utf-8") as fh:
            weights = json.load(fh)["weights"]
        title, _, body = text.strip().partition("\n")
        facts = p.facts(title, body, now)
        for n, i in enumerate(sorted(facts, key=lambda i: -sum(w * facts[i][k] for k, w in weights.items()))[:a.top], 1):
            why = sorted(((weights[k] * facts[i][k], k) for k in weights), reverse=True)[:3]
            day = time.strftime("%Y-%m-%d", time.gmtime(p.ts[i]))
            print(f"{n}. {p.shas[i][:10]} {day} {p.c[i]['message'].splitlines()[0][:80]}\n     because: {', '.join(k for _, k in why)}")
        return
    qs = collect(a.projects, a.titles)
    with ProcessPoolExecutor(min(16, os.cpu_count() or 1)) as pool:
        learned = held_out(qs, pool)
    for p, (_, choice) in learned.items():
        print(f"{p}: chosen without it: {choice[0]}, strength {choice[1]}")
    reports = [q for q in qs if q["kind"] == "report"]
    groups = {"fix titles": [q for q in qs if q["kind"] == "title"], "REAL REPORTS, all": reports,
              "real reports, new": [q for q in reports if not q["seen"]], "real reports, seen before": [q for q in reports if q["seen"]],
              **{f"real reports, {p}": [q for q in reports if q["repo"] == p] for p in sorted({q["repo"] for q in reports})}}
    result = {}
    for label, part in groups.items():
        if part:
            result[label] = table(part, learned)
            show(label, result[label])
    if a.json_out:
        with open(a.json_out, "w", encoding="utf-8") as fh:
            json.dump({"places": result, "learned": {p: {"weights": w, "choice": c} for p, (w, c) in learned.items()}}, fh, indent=1)
    if a.write:
        name, l2 = Counter(c for _, c in learned.values()).most_common(1)[0][0]
        with open(store, "w", encoding="utf-8", newline="\n") as fh:
            json.dump({"learned_on": sorted(learned), "facts": name, "l2": l2, "weights": learn(qs, SETS[name], l2)}, fh, indent=1)
        print("wrote", store)


if __name__ == "__main__":
    main()
