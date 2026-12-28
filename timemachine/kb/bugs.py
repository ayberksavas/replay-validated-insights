"""BugKB: the bugs a repository has had, as of T (runs in the sandbox).

Every bug fix the KnowledgeBase knows at T is traced back by the host (SZZ, released fixes only; the same rule as
the oracle, basic or meta) to the commits that wrote the lines it changed. One record per fix:
- the fix: subject, date, the issue it closes (title, labels), a bug type from its subject and files;
- where: the functions and files it changed;
- what: the lines it removed (what was wrong) and the lines it added (how it was fixed);
- who: the commits whose lines it changed (the bug-introducing commits) and their authors.
Indexed by function, file and introducing commit, plus a BM25 search over the buggy and fixed lines, so for a new
diff the most similar past bugs can be found (Output 4, "similar bug from diffs", which feeds Output 1).
Numbers derived from it (bugs per function, bugs per line written in a file, an author's bug rate) feed the
learned scorer (kb/learn.py). Nothing here comes from after T: the host serves diffs and SZZ only for released
commits, and the KnowledgeBase only holds events <= T.
"""
import re
from collections import Counter, defaultdict

from .bm25 import BM25, tokenize
from .evidence import Evidence, FuncDiffs
from .links import closes

CATEGORIES = [
    ("security", r"secur|cve|vulnerab|inject|xss|csrf|saniti[sz]|escape"),
    ("concurrency", r"thread|race|deadlock|concurren|\basync|await|\block"),
    ("performance", r"\bslow|perf\b|performance|memory|leak|speed|timeout|hang"),
    ("compatibility", r"python ?[23]\.|py3|py2|compat|deprecat|windows|macos|linux|platform|unicode|encod|version|support for"),
    ("crash/exception", r"crash|exception|error|traceback|raise|typeerror|keyerror|attributeerror|valueerror|indexerror|\bnone\b|fail"),
    ("regression", r"regression|revert|broke|broken"),
    ("types", r"typ(e|ing) (hint|annotation)|annotation|mypy|pyright|typing"),
    ("docs/typo", r"typo|\bdocs?\b|documentation|spelling|docstring"),
    ("build/packaging", r"\bbuild|packag|setup\.py|install|depend|requirement|\bci\b|release|wheel|pyproject"),
]
CAT_RE = [(n, re.compile(p, re.I)) for n, p in CATEGORIES]


def bug_category(text: str) -> str:
    for name, rx in CAT_RE:
        if rx.search(text or ""):
            return name
    return "logic"


class BugKB:
    def __init__(self, funcdiffs=None, lines_per_function=4):
        self.fd = funcdiffs or FuncDiffs()
        self.lines_per_function = lines_per_function
        self.bugs = {}                          # fix sha -> record
        self.by_func = defaultdict(set)         # (path, function) -> fix shas
        self.by_path = defaultdict(set)         # code path -> fix shas
        self.by_intro = defaultdict(set)        # bug-introducing commit -> fix shas
        self.author_bugs = Counter()            # author -> bugs introduced
        self.lines_written = Counter()          # code path -> lines added by every commit so far
        self._bm25 = BM25()
        self._done = 0
        self.stats = Counter()

    # ---- update, once per step ----
    def update(self, view, kb):
        shas = list(kb._commits)
        for sha in shas[self._done:]:
            for f in kb.commit_files(sha):
                if not f["is_test"] and not f["is_doc"]:
                    self.lines_written[f["path"]] += f["added"] or 0
        self._done = len(shas)
        for fx in sorted(kb.fix_shas - self.bugs.keys(), key=lambda s: (kb.commit(s)["ts"], s)):
            self._add(view, kb, fx)
        for fx, b in self.bugs.items():         # a fix whose bug label was removed later stops counting
            b["active"] = fx in kb.fix_shas

    def _add(self, view, kb, fx):
        c = kb.commit(fx)
        try:
            intro = [s for s in view.introducers(fx) if s != fx and kb.commit(s) and kb.commit(s)["ts"] <= c["ts"]]
        except Exception:  # noqa: BLE001 - SZZ failed on the host: the bug is still known, its origin is not
            intro = []
            self.stats["szz_errors"] += 1
        paths = [f["path"] for f in kb.commit_files(fx) if not f["is_test"] and not f["is_doc"]]
        lines = {k: v for k, v in self.fd.lines(view, fx).items() if k[0] in paths}
        subject = (c["message"] or "").split("\n")[0]
        issue, labels = "", []
        for n in sorted(closes(c["message"] or "")):
            info = kb.issues.get(n)
            if info and not info["is_pr"] and info["ts"] <= c["ts"]:
                issue, labels = info["title"], kb.labels(n)
                break
        k = self.lines_per_function
        rec = {"id": f"b{len(self.bugs) + 1}", "fix": fx, "ts": c["ts"], "subject": subject, "issue": issue,
               "labels": labels, "category": bug_category(f"{subject} {issue}"), "paths": paths,
               "funcs": sorted(lines), "intro": intro, "intro_subjects": [(kb.commit(s)["message"] or "").split("\n")[0] for s in intro],
               "buggy": {f"{p}:{n}": x["minus"][:k] for (p, n), x in sorted(lines.items()) if x["minus"]},
               "fixed": {f"{p}:{n}": x["plus"][:k] for (p, n), x in sorted(lines.items()) if x["plus"]},
               "active": True}
        self.bugs[fx] = rec
        for key in lines:
            self.by_func[key].add(fx)
        for p in paths:
            self.by_path[p].add(fx)
        for s in intro:
            self.by_intro[s].add(fx)
        for a in {kb.commit(s)["author"] for s in intro}:
            self.author_bugs[a] += 1
        words = [n for _, n in lines] + [l for x in lines.values() for l in x["minus"] + x["plus"]] + [subject, issue]
        self._bm25.add(fx, tokenize(" ".join(words)))
        self.stats["bugs"] += 1
        self.stats["traced"] += bool(intro)

    # ---- queries (everything here is known at T) ----
    def _active(self, fixes, exclude_intro=None):
        out = [self.bugs[f] for f in fixes if self.bugs[f]["active"] and not (exclude_intro and exclude_intro in self.bugs[f]["intro"])]
        return sorted(out, key=lambda b: (b["ts"], b["fix"]))

    def func_bugs(self, path, name, exclude_intro=None):
        """Bugs whose fix changed this function (bugs that lived in it), not counting ones this commit introduced."""
        return self._active(self.by_func.get((path, name), ()), exclude_intro)

    def path_bugs(self, path):
        return self._active(self.by_path.get(path, ()))

    def density(self, path):
        """Bugs fixed in a file per 1,000 lines ever written to it (smoothed so new files are not extreme)."""
        return 1000.0 * len(self.path_bugs(path)) / (self.lines_written[path] + 200)

    def author_rate(self, author, kb):
        """Share of an author's commits that later needed a bug fix (smoothed toward 0)."""
        return self.author_bugs[author] / (kb.author_commits(author) + 5)

    def traced(self, sha):
        """Released fixes whose blame lands on lines this commit wrote."""
        return self._active(self.by_intro.get(sha, ()))

    def similar(self, tokens, k=3, exclude_intro=None):
        """[(bug record, score)]: the past bugs whose buggy and fixed lines share the most rare words with `tokens`.
        exclude_intro: the commit under review; bugs it introduced and its own record (when it is a fix) are left out."""
        out = []
        for fx, score in self._bm25.search(tokens, k * 4):
            b = self.bugs[fx]
            if b["active"] and fx != exclude_intro and not (exclude_intro and exclude_intro in b["intro"]):
                out.append((b, round(score, 4)))
            if len(out) >= k:
                break
        return out

    def summary(self):
        active = [b for b in self.bugs.values() if b["active"]]
        return {"bugs": len(active), "traced": sum(bool(b["intro"]) for b in active),
                "functions_with_bugs": len({k for k, v in self.by_func.items() if v}),
                "categories": dict(Counter(b["category"] for b in active).most_common(6))}


class DeepKB:
    """The detailed knowledge base, refreshed once per step: function-level diffs, evidence facts and bug records."""

    def __init__(self):
        self.fd = FuncDiffs()
        self.ev = Evidence(funcdiffs=self.fd)
        self.bugs = BugKB(self.fd)
        self._step = None

    def refresh(self, view, kb):
        if self._step != view.as_of:
            self.ev.update(kb)
            self.bugs.update(view, kb)
            self._step = view.as_of
