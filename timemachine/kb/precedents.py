"""KB v2: past changes of this repository that look like the task, shown as real code (runs in the sandbox, no LLM).

The wiki tells what happened; this shows how it was done. For one task:
1. Noise is left out: commits about typos, style, version bumps and the like, the files of build servers, and commits
   without source files or with very many of them.
2. The rest is ranked by five signals with equal weight, each relative to the best commit of the task: words of the
   title and of the whole task in the commit message and the issues it names, words of the task in the changed lines
   and in the names of the changed functions, and whether it touched a file the code search found.
3. A commit below FLOOR is not shown. A task that resembles nothing gets nothing, instead of the best of a bad lot.
4. Of each commit only the hunks closest to the task are shown.
Around the code being changed it adds who calls it and which tests use it.
The signals and FLOOR were chosen on 200 jwst issues (docs/KB_COMPARE.md), never on click or python-on-whales.

shuffled=True is the placebo: unrelated past changes and unrelated functions, in the same form and about as long.
Commits that name the task's own issue are never used (`hide`, see facts.own_numbers).
"""
import re
import zlib
from collections import defaultdict
from datetime import datetime, timezone

from ..system.watcher import CI_RE
from .bm25 import BM25, tokenize
from .code import TEST_RE, is_source
from .evidence import FuncDiffs
from .lookup import definitions

NOISE_RE = re.compile(r"\b(typos?|spelling|lint\w*|flake8|pylint|ruff|isort|pep ?8|pre-commit|whitespaces?|reformat\w*|bump\w*|"
                      r"change ?log|docstrings?|mypy|type hints?|dependabot|copyright|readme|code style)\b|^merge |"
                      r"^(update|upgrade|pin|unpin|release)\b.*\b(depend\w*|requirements?|versions?|deps|project files)\b", re.I)
MAX_FILES = 15          # source files; a larger commit is a sweep, not an example
POOL = 80               # commits per text search whose diffs are looked at
NEAR_FILES, NEAR = 3, 15    # and the latest commits on the first candidate files
FLOOR = 2.5             # of at most 5 (one point per signal)
# a signal is divided by the best value of the task, but at least by this (the lowest twentieth on jwst), so that a
# task that matches nothing does not turn its least bad match into a perfect one
LEAST = {"title": 11.0, "text": 30.0, "lines": 0.7, "names": 0.5}
SHOWN = 3
HUNK_RE = re.compile(r"^@@ .*?@@ ?(.*)$")
FILE_RE = re.compile(r"^diff --git a/.*? b/(.*)$")


def is_example(path: str) -> bool:
    """Source files, without the set-up of build servers."""
    return is_source(path) and not CI_RE.search(path) and "Jenkinsfile" not in path


def is_noise(subject: str) -> bool:
    return bool(NOISE_RE.search(subject or ""))


def hunks_of(diff: str) -> list:
    """[(path, hunk text)] of the source files of a diff."""
    out, path = [], None
    for line in diff.splitlines():
        m = FILE_RE.match(line)
        if m:
            path = m.group(1) if is_example(m.group(1)) else None
        elif path and line.startswith("@@"):
            out.append((path, [line]))
        elif path and out and out[-1][0] == path and line[:1] in ("+", "-", " ") and not line.startswith(("+++ ", "--- ")):
            out[-1][1].append(line)
    return [(p, "\n".join(ls)) for p, ls in out]


def pick_hunks(hunks, words, paths, max_chars) -> str:
    """The hunks closest to the task, in their original order, under one header per file."""
    def rank(i):
        p, h = hunks[i]
        toks = set(tokenize("\n".join(l for l in h.splitlines() if l[:1] in "+-@")))
        return (-(len(toks & words) / (len(toks) + 8) ** 0.5 + 0.5 * (p in paths)), i)
    keep, used = {}, 0
    for i in sorted(range(len(hunks)), key=rank):
        p, h = hunks[i]
        head = 0 if any(hunks[j][0] == p for j in keep) else len(p) + 5
        room = max_chars - used - head
        if len(h) + 1 > room:
            if keep or room < 80:
                continue
            h = h[:room].rsplit("\n", 1)[0] + "\n..."       # even the best hunk is too long: its start
        keep[i] = h
        used += len(h) + 1 + head
    out, last = [], None
    for i in sorted(keep):
        if hunks[i][0] != last:
            last = hunks[i][0]
            out.append(f"--- {last}")
        out.append(keep[i])
    return "\n".join(out)


class Precedents:
    """Keeps its index between steps; a step costs only the new commits. A diff is fetched when it is first needed."""

    def __init__(self, kb):
        self.kb = kb
        self.fd = FuncDiffs()
        self.files = {}                     # sha -> source files, for the commits that may be shown
        self._of = defaultdict(list)        # path -> those commits, oldest first
        self._bm25 = BM25()
        self._seen = set()
        self._words = {}                    # sha -> (words of the changed lines and names, words of the names)
        self._hunks = {}

    def refresh(self):
        for sha in self.kb._commits:
            if sha in self._seen:
                continue
            self._seen.add(sha)
            message = self.kb.commit(sha)["message"] or ""
            files = [f["path"] for f in self.kb.commit_files(sha) if is_example(f["path"])]
            if not 0 < len(files) <= MAX_FILES or is_noise(message.split("\n")[0]):
                continue
            self.files[sha] = files
            for p in files:
                self._of[p].append(sha)
            named = [self.kb.issues[n] for n in sorted(self.kb.commit_refs.get(sha, ())) if n in self.kb.issues]
            self._bm25.add(sha, tokenize(" ".join([message[:1500], *(f"{i['title']} {(i['body'] or '')[:600]}" for i in named)])))

    def _hidden(self, sha, hide):
        return bool(self.kb.commit_refs.get(sha, set()) & hide)

    def words(self, view, sha):
        if sha not in self._words:
            got = {k: v for k, v in self.fd.lines(view, sha).items() if is_source(k[0])}
            names = set(tokenize(" ".join(n for _, n in got)))
            self._words[sha] = names | set(tokenize(" ".join(l for v in got.values() for l in v["plus"] + v["minus"]))), names
        return self._words[sha]

    def hunks(self, view, sha):
        if sha not in self._hunks:
            try:
                self._hunks[sha] = hunks_of(view.diff(sha)[:200_000])
            except Exception:  # noqa: BLE001 - git could not show it: the commit is not shown either
                self._hunks[sha] = []
        return self._hunks[sha]

    # ---- which commits ----
    def rank(self, view, title, text, pool, hide=()) -> list:
        """[(score, sha)] of the commits that look like the task, best first. pool: the files the code search found."""
        self.refresh()
        hide, q = set(hide), set(tokenize(text))
        sig = {"title": dict(self._bm25.search(tokenize(title), POOL)), "text": dict(self._bm25.search(tokenize(text), POOL)),
               "lines": {}, "names": {}}
        near = [s for p in pool[:NEAR_FILES] for s in self._of.get(p, ())[-NEAR:]]
        shas = [s for s in dict.fromkeys([*sig["title"], *sig["text"], *near]) if not self._hidden(s, hide)]
        for s in shas:
            words, names = self.words(view, s)
            sig["lines"][s] = len(words & q) / (len(words) + 8) ** 0.5
            sig["names"][s] = len(names & q) / (len(names) + 3) ** 0.5
        best = {k: max([LEAST[k], *(v.get(s, 0.0) for s in shas)]) for k, v in sig.items()}
        place = {p: 1 / (1 + i) for i, p in enumerate(pool)}
        score = {s: sum(v.get(s, 0.0) / best[k] for k, v in sig.items()) + max((place.get(p, 0.0) for p in self.files[s]), default=0.0) for s in shas}
        return sorted(((round(x, 4), s) for s, x in score.items()), key=lambda r: (-r[0], r[1]))

    def _unrelated(self, view, ranked, pool, hide, seed, n):
        """Placebo: commits that share no candidate file and were not even considered for the task."""
        near = {s for _, s in ranked}
        order = sorted((s for s in self.files if s not in near and not self._hidden(s, hide) and not set(self.files[s]) & set(pool)),
                       key=lambda s: zlib.crc32(f"{seed}|{s}".encode()))
        return [s for s in order[:n * 3] if self.hunks(view, s)][:n]

    # ---- as text ----
    def _title(self, sha, code=True):
        c = self.kb.commit(sha)
        day = datetime.fromtimestamp(c["ts"], timezone.utc).strftime("%Y-%m-%d")
        subject = (c["message"] or "").split("\n")[0][:110]
        issue = next((self.kb.issues[n]["title"] for n in sorted(self.kb.commit_refs.get(sha, ()))
                      if n in self.kb.issues and not self.kb.issues[n]["is_pr"]), "")
        out = f"{day} `{sha[:7]}` {subject}" + (f"\nissue: {issue[:140]}" if issue and issue[:40] not in subject else "")
        tests = [f["path"] for f in self.kb.commit_files(sha) if f["is_test"]][:2]
        return out + (f"\ntests changed with it: {', '.join(tests)}" if tests and code else "")

    def changes(self, view, title, text, pool, paths, hide=(), budget=4500, code=True, shuffled=False, seed="", shown=SHOWN):
        """-> ([sha], text). code=False: only what was changed and where, for picking files; True: the code itself."""
        hide = set(hide)
        ranked = self.rank(view, title, text, pool, hide)
        real = [s for x, s in ranked if x >= FLOOR][:shown]
        if code:
            real = [s for s in real if self.hunks(view, s)]
        words, got = set(tokenize(text)), []
        for i, sha in enumerate(real):
            room = (budget - sum(len(b) + 2 for _, b in got)) // (len(real) - i) - 2
            block = self._block(view, sha, code, words, paths, room)
            if block:
                got.append((sha, block))
        if shuffled:
            got = self._placebo(view, [b for _, b in got], ranked, pool, hide, code, seed)
        return [s for s, _ in got], "\n\n".join(b for _, b in got)

    def _block(self, view, sha, code, words, paths, room) -> str:
        """One past change in at most `room` characters ('' when nothing useful fits)."""
        head = self._title(sha, code)
        if code:
            body = pick_hunks(self.hunks(view, sha), words, paths, room - len(head) - 1)
        else:
            funcs = sorted({n for p, n in self.fd.lines(view, sha) if is_source(p)})
            body = f"changed: {', '.join(self.files[sha][:5])}" + (f" ({', '.join(funcs[:6])})" if funcs else "")
        return f"{head}\n{body}" if body and len(head) + len(body) < room else ""

    def _placebo(self, view, blocks, ranked, pool, hide, code, seed):
        """For each real block the unrelated change whose text is closest in length."""
        others, out = self._unrelated(view, ranked, pool, hide, seed, 12 * len(blocks)), []
        for b in blocks:
            made = [(s, self._block(view, s, code, set(), (), len(b) + 40)) for s in others if s not in {x for x, _ in out}]
            made = [m for m in made if m[1]]
            if made:
                out.append(min(made, key=lambda m: abs(len(m[1]) - len(b))))
        return out

    def history(self, view, path, name, hide=(), budget=1500, shuffled=False, seed="", shown=2) -> str:
        """The latest changes to one function (or file, when name is empty): what the KB adds to an answer."""
        self.refresh()
        hide = set(hide)
        mine = [s for s in reversed(self._of.get(path, ())) if not self._hidden(s, hide)][:40]
        if name:
            mine = [s for s in mine if (path, name) in self.fd.lines(view, s)]
        mine = [s for s in mine if self.hunks(view, s)][:shown]
        shas = self._unrelated(view, [(0, s) for s in self._of.get(path, ())], [path], hide, f"{seed}|{path}|{name}", len(mine)) if shuffled else mine
        out = []
        for s in shas:
            got = [h for h in self.hunks(view, s) if shuffled or h[0] == path]
            out.append(f"{self._title(s, False)}\n{pick_hunks(got, set(tokenize(name)), (), budget // len(shas) - 200)}")
        return "\n\n".join(out)


def related_code(code, names, paths, budget=1500, shuffled=False, seed="") -> str:
    """Who calls the functions about to be changed, and which tests use them. names: what Claude said it would change."""
    mine = [n for n in dict.fromkeys(names) if any(definitions(code.read(p), n) for p in paths)][:3]
    if shuffled and mine:       # the same facts about functions of other files
        others = [p for p in code.files() if p.endswith(".py") and p not in paths]
        others.sort(key=lambda p: zlib.crc32(f"{seed}|{p}".encode()))
        found = [n for p in others[:30] for n in code.outline(p, 3) if not n.startswith(("...", "__"))]
        mine, paths = found[:len(mine)], ()
    texts = {p: code.read(p) for p in code.files(source_only=False) if p.endswith(".py")} if mine else {}
    out, used = [], 0
    for n in mine:
        rx, calls, tests = re.compile(rf"\b{re.escape(n)}\b"), [], []
        for p, text in texts.items():
            if n not in text:
                continue
            is_test, current = bool(TEST_RE.search(p)), None
            for i, line in enumerate(text.splitlines(), 1):
                d = re.match(r"\s*(?:async\s+)?def\s+(\w+)", line)
                current = d.group(1) if d else current
                if not rx.search(line) or re.match(r"\s*(#|(async\s+def|def|class|from|import)\s)", line):
                    continue
                if is_test:
                    if current and current.startswith("test") and f"{p}::{current}" not in tests:
                        tests.append(f"{p}::{current}")
                elif f"{n}(" in line or p not in paths:
                    calls.append(f"{p}:{i}: {line.strip()[:110]}")
        part = [f"`{n}`"]
        part += ["  used in " + c for c in calls[:3]] + ([f"  and {len(calls) - 3} more places"] if len(calls) > 3 else [])
        part += ["  tested by " + t for t in tests[:3]] + ([f"  and {len(tests) - 3} more tests"] if len(tests) > 3 else [])
        block = "\n".join(part)
        if len(part) > 1 and used + len(block) + 1 <= budget:
            out.append(block)
            used += len(block) + 1
    return "\n".join(out)
