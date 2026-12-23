"""Evidence: richer facts about one commit for the Claude reviewer (runs in the sandbox).

The KnowledgeBase gives file-level numbers (how often a file changed or was fixed). A reviewer can do more with
concrete history, so for each reviewed commit this adds, from data visible at T only:
- functions: the functions the commit changed and how often each was changed / fixed before (from the diffs of
  earlier commits on the same files);
- past bugs: earlier fixes that touched those functions, with the lines they changed (precedent to read, not a
  number: a formula cannot use it, a reviewer can);
- known bugs / similar past bugs (with a BugKB, kb/bugs.py): bugs traced to these functions, and the past bugs whose
  buggy and fixed lines look most like this diff, with how they were fixed;
- traced: fixes released after the commit (and before T) whose SZZ blame lands on lines it wrote, so a bug in
  this very commit is already known;
- partners: files that usually change together with the commit's files but were left out (a test that always
  moved with this module and did not this time);
- context: the description of the pull request the commit came from, the review comments written before the
  merge, and the issues it closes (labels and the start of their text).
Every diff comes from the host, which refuses commits after T; SZZ comes from the host for released fixes only.
`facts[sha]` keeps the same facts as numbers for the learned scorer (kb/learn.py).
"""
import re
from collections import Counter, defaultdict

from ..system.watcher import CTX_NAME_RE, parse_diff
from .bm25 import tokenize
from .links import closes, refs

DAY = 86400
PR_SUBJECT_RE = re.compile(r"\(#(\d+)\)\s*$")


def _clip(text, n):
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def _subject(kb, sha, n=70):
    return _clip((kb.commit(sha)["message"] or "").split("\n")[0], n)


def _day(t):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m")


def _lines_by_function(diff, per_function=6):
    """{(path, function): {"lines": first changed lines in order, "minus": removed, "plus": added}} from a
    function-aware diff (hunk headers name the function)."""
    out, path, name = {}, None, None
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            m = re.match(r"diff --git a/(.+?) b/(.+)$", line)
            path, name = (m.group(2) if m else None), None
        elif line.startswith("@@"):
            m = CTX_NAME_RE.search(line.rsplit("@@", 1)[-1])
            name = m.group(1) if m else None
        elif line[:1] in "+-" and not line.startswith(("+++", "---")) and path and name and line[1:].strip():
            got = out.setdefault((path, name), {"lines": [], "minus": [], "plus": []})
            text = line[0] + " " + line[1:].strip()
            if len(got["lines"]) < 4:
                got["lines"].append(text)
            side = got["plus" if line[0] == "+" else "minus"]
            if len(side) < per_function:
                side.append(line[1:].strip())
    return out


class FuncDiffs:
    """What each released commit changed, function by function (one function-aware diff from the host per commit,
    parsed once and kept compact). Shared by Evidence and BugKB."""

    def __init__(self):
        self._names = {}                        # sha -> {path: set of function names it changed}
        self._lines = {}                        # sha -> {(path, function): {"lines", "minus", "plus"}}
        self.stats = Counter()

    def _load(self, view, sha):
        try:
            try:
                text = view.diff(sha, funcs=True)
            except TypeError:                   # a view without the function-aware diff (in-process TimeView)
                text = view.diff(sha)
            parsed = parse_diff(text[:200_000])
        except Exception:  # noqa: BLE001 - the host refused or git failed: no function facts for it
            text, parsed = "", {}
            self.stats["diff_errors"] += 1
        self._names[sha] = {p: set(x["touched"]) | set(x["added_defs"]) | set(x["removed_defs"]) for p, x in parsed.items()}
        self._lines[sha] = _lines_by_function(text[:200_000]) if parsed else {}
        self.stats["diffs"] += 1

    def names(self, view, sha):
        if sha not in self._names:
            self._load(view, sha)
        return self._names[sha]

    def lines(self, view, sha):
        if sha not in self._lines:
            self._load(view, sha)
        return self._lines[sha]


class Evidence:
    def __init__(self, max_hist=30, hist_days=730, co_max_files=8, co_min=3, co_conf=0.6, max_funcs=4, max_bugs=2,
                 max_comments=2, max_similar=2, min_similar=20.0, funcdiffs=None):
        self.max_hist, self.hist_days, self.co_max_files, self.max_comments = max_hist, hist_days, co_max_files, max_comments
        self.co_min, self.co_conf, self.max_funcs, self.max_bugs = co_min, co_conf, max_funcs, max_bugs
        # a past bug is shown as similar when it lived in the same file or folder, or its match scores >= min_similar
        # (BM25; below that, matches on real data were mostly shared common words, e.g. "version")
        self.max_similar, self.min_similar = max_similar, min_similar
        self.fd = funcdiffs or FuncDiffs()
        self._done = 0                          # commits of the KB already indexed (the KB only grows)
        self._by_path = defaultdict(list)       # path -> [sha] in release order
        self._n = Counter()                     # path -> commits that changed it (small commits only)
        self._co = defaultdict(Counter)         # path -> {other path: times changed together}
        self._szz = {}                          # released fix -> commits whose lines it changed
        self.facts = {}                         # sha -> the latest facts as numbers (for the learned scorer)
        self.facts_at = {}                      # sha -> the step (T) those facts were computed at
        self.stats = Counter()

    # ---- index, once per step: O(new commits) ----
    def update(self, kb):
        shas = list(kb._commits)
        for sha in shas[self._done:]:
            files = [f["path"] for f in kb.commit_files(sha)]
            for p in files:
                self._by_path[p].append(sha)
            if 1 < len(files) <= self.co_max_files:
                for a in files:
                    self._n[a] += 1
                    for b in files:
                        if a != b:
                            self._co[a][b] += 1
            elif len(files) == 1:
                self._n[files[0]] += 1
        self._done = len(shas)

    def _changed(self, view, sha):
        return self.fd.names(view, sha)

    def _introducers(self, view, fix):
        if fix not in self._szz:
            try:
                self._szz[fix] = set(view.introducers(fix))
            except Exception:  # noqa: BLE001
                self._szz[fix] = set()
            self.stats["szz"] += 1
        return self._szz[fix]

    # ---- facts for one commit ----
    def lines(self, view, kb, sha, code_paths, all_paths, bugkb=None):
        c = kb.commit(sha)
        out = []
        facts = {"n_funcs": 0, "func_fixes": 0, "func_bugs": 0, "similar_top": 0.0, "traced": 0, "missing": 0,
                 "pr_comments": -1, "bug_issue": 0, "density": 0.0}
        mine = self._changed(view, sha)
        funcs, bugs, known = [], [], []
        since = c["ts"] - self.hist_days * DAY
        for p in code_paths:
            names = sorted(mine.get(p, ()))[: self.max_funcs]
            if bugkb is not None:
                facts["density"] = max(facts["density"], bugkb.density(p))
            if not names:
                continue
            hist = [s for s in self._by_path[p] if s != sha and kb.commit(s)["ts"] >= since][-self.max_hist:]
            for n in names:
                touched = [s for s in hist if n in self._changed(view, s).get(p, ())]
                fixes = [s for s in touched if kb.is_fix(s)]
                facts["n_funcs"] += 1
                facts["func_fixes"] += len(fixes)
                funcs.append(f"{p.rsplit('/', 1)[-1]}:{n} {len(touched)}c/{len(fixes)}f")
                for s in reversed(fixes):
                    if len(bugs) < self.max_bugs and s not in [b[0] for b in bugs]:
                        bugs.append((s, n, p))
                if bugkb is not None:
                    found = bugkb.func_bugs(p, n, exclude_intro=sha)
                    facts["func_bugs"] += len(found)
                    if found:
                        cats = Counter(b["category"] for b in found)
                        known.append(f"{n} {len(found)} ({', '.join(k for k, _ in cats.most_common(2))})")
        if funcs:
            out.append("functions changed (earlier commits/fixes on each, last 2 years): " + ", ".join(funcs[:6]))
        if known:
            out.append("bugs traced to these functions before: " + "; ".join(known[:4]))
        for s, n, p in bugs:
            out.append(f'earlier fix in {n} ({"before" if kb.commit(s)["ts"] < c["ts"] else "after"} it): "{_subject(kb, s)}"')
            out += ["    " + _clip(l, 100) for l in self.fd.lines(view, s).get((p, n), {}).get("lines", [])]
        if bugkb is not None:
            out += self._similar(view, kb, bugkb, sha, code_paths, mine, facts, skip={s for s, _, _ in bugs})
            traced = bugkb.traced(sha)
            if traced:
                out.append("already traced: " + "; ".join(f'released fix "{_clip(b["subject"], 70)}" changed lines this commit wrote'
                                                          for b in traced[:2]))
            facts["traced"] = len(traced)
        else:
            traced = []
            for p in code_paths:
                for s in self._by_path[p]:
                    if s != sha and kb.is_fix(s) and kb.commit(s)["ts"] > c["ts"] and s not in traced \
                            and sha in self._introducers(view, s):
                        traced.append(s)
            if traced:
                out.append("already traced: " + "; ".join(f'released fix "{_subject(kb, s)}" changed lines this commit wrote'
                                                          for s in traced[:2]))
            facts["traced"] = len(traced)
        here = set(all_paths)
        missing = []
        for p in code_paths:
            n = self._n[p] - (1 <= len(all_paths) <= self.co_max_files)   # changes of p, not counting this commit
            for q, k in self._co[p].most_common(6):                       # q is not here, so k never counts it
                if q not in here and k >= self.co_min and n > 0 and k / n >= self.co_conf and q not in [m[0] for m in missing]:
                    missing.append((q, k, n))
        if missing:
            out.append("usually changed together, not in this commit: " + ", ".join(f"{q} ({k} of {n})" for q, k, n in missing[:3]))
        facts["missing"] = len(missing)
        ctx = self._context(view, kb, c, facts)
        if ctx:
            out.append(ctx)
        self.facts[sha] = facts
        self.facts_at[sha] = getattr(view, "as_of", None)
        self.stats["packets"] += 1
        self.stats["packets_with_facts"] += bool(out)
        return out

    def _similar(self, view, kb, bugkb, sha, code_paths, mine, facts, skip=()):
        """The past bugs most like this diff (BugKB search over buggy/fixed lines), with what was written and how it
        was fixed. Bugs this commit introduced itself are 'already traced', not precedent."""
        changed = self.fd.lines(view, sha)
        words = [n for p in code_paths for n in mine.get(p, ())]
        for (p, n), x in changed.items():
            if p in code_paths:
                words += x["minus"] + x["plus"]
        words.append((kb.commit(sha)["message"] or "").split("\n")[0])
        dirs = {p.rsplit("/", 1)[0] for p in code_paths if "/" in p}
        near = lambda b: set(b["paths"]) & set(code_paths) or {p.rsplit("/", 1)[0] for p in b["paths"] if "/" in p} & dirs
        hits = bugkb.similar(tokenize(" ".join(words)), k=self.max_similar + len(skip) + 2, exclude_intro=sha)
        hits = [(b, s) for b, s in hits if b["fix"] not in skip and (s >= self.min_similar or near(b))][: self.max_similar]
        facts["similar_top"] = hits[0][1] if hits else 0.0
        out = []
        for b, score in hits:
            where = b["funcs"][0][1] if b["funcs"] else (b["paths"][0].rsplit("/", 1)[-1] if b["paths"] else "?")
            head = (f'similar past bug {b["id"]} ({_day(b["ts"])}, {b["category"]}) in {where}: '
                    + (f'written by "{_clip(b["intro_subjects"][0], 60)}", ' if b["intro_subjects"] else "")
                    + f'fixed by "{_clip(b["subject"], 70)}"'
                    + (f' [issue "{_clip(b["issue"], 60)}"]' if b["issue"] else ""))
            out.append(head)
            key = next(iter(b["buggy"]), None)
            if key:
                out += ["    bug: - " + _clip(l, 90) for l in b["buggy"][key][:2]]
                out += ["    fix: + " + _clip(l, 90) for l in b["fixed"].get(key, [])[:2]]
        return out

    def _context(self, view, kb, c, facts):
        subject = (c["message"] or "").split("\n")[0]
        m = PR_SUBJECT_RE.search(subject)
        parts = []
        pr = kb.issues.get(int(m.group(1))) if m else None
        text = c["message"] or ""
        if pr and pr["is_pr"] and pr["ts"] <= c["ts"]:
            n = int(m.group(1))
            before = [x for x in view.comments(n) if x["ts"] <= c["ts"]]
            facts["pr_comments"] = len(before)
            parts.append(f"PR: {len(before)} comments before merge" + (f'; says: "{_clip(pr["body"], 160)}"' if pr["body"].strip() else "; no description"))
            said = [x for x in before if x["body"] and not (x["author"] or "").endswith("[bot]")][: self.max_comments]
            if said:
                parts.append("reviewers said: " + " / ".join(f'"{_clip(x["body"], 140)}"' for x in said))
            text += "\n" + pr["body"]
        linked = []
        for n in sorted(closes(text) | (refs(subject) - ({int(m.group(1))} if m else set()))):
            info = kb.issues.get(n)
            if info and not info["is_pr"] and info["ts"] <= c["ts"]:
                labels = kb.labels(n)
                facts["bug_issue"] = max(facts["bug_issue"], int(any("bug" in l.lower() for l in labels)))
                linked.append(f'"{_clip(info["title"], 60)}"' + (f" [{', '.join(labels[:3])}]" if labels else "")
                              + (f': "{_clip(info["body"], 160)}"' if info["body"].strip() else ""))
        if linked:
            parts.append("addresses issue " + "; ".join(linked[:2]))
        return " | ".join(parts)
