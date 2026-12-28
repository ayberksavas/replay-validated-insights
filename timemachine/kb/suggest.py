"""Files the knowledge base would add to the candidates of a change task (runs in the sandbox, no LLM).

A search of the code finds files that share words with the task. History and structure know files that do not:
- cochange  files that changed in the same commits as the candidates the code search ranked first
- issues    files changed for earlier issues with similar words
- commits   files changed by earlier commits with similar messages
- imports   files that import, or are imported by, the candidates ranked first
Each source ranks its own files; the lists in USED are merged by reciprocal rank, so no source needs a weight.
USED was chosen on 200 jwst issues (docs/KB_COMPARE.md); the other sources are only recorded, for analysis.
Commits that name the task's own issue are never used (`hide`, see facts.own_numbers).
"""
import math
from collections import defaultdict

from .bm25 import BM25, tokenize
from .code import is_source

SOURCES = ("cochange", "issues", "commits", "imports")
USED = ("commits", "issues")
MAX_FILES = 30        # a commit touching more files (a reformat, a rename) says nothing about which belong together
RRF = 10              # reciprocal-rank constant: small, because only the first few files of a list matter
DEPTH = 10            # files a source may contribute


class FileSuggester:
    """Keeps its indexes between steps; a step costs only the new commits."""

    def __init__(self, kb):
        self.kb = kb
        self._commits_of = defaultdict(list)        # path -> commits that touched it
        self._files = {}                            # sha -> source files (only commits of a useful size)
        self._messages = BM25()
        self._seen = set()

    def refresh(self):
        for sha in self.kb._commits:                # in arrival order, so that a rerun gives the same prompts
            if sha in self._seen:
                continue
            self._seen.add(sha)
            files = [f["path"] for f in self.kb.commit_files(sha) if is_source(f["path"])]
            if 0 < len(files) <= MAX_FILES:
                self._files[sha] = files
                self._messages.add(sha, tokenize(self.kb.commit(sha)["message"] or ""))
                for p in files:
                    self._commits_of[p].append(sha)

    def _hidden(self, sha, hide):
        return bool(self.kb.commit_refs.get(sha, set()) & hide)

    def _cochange(self, text, ranked, arch, hide):
        out = defaultdict(float)
        for r, p in enumerate(ranked):
            shas = [s for s in self._commits_of.get(p, ()) if not self._hidden(s, hide)]
            for s in shas:
                for q in self._files[s]:
                    if q != p:       # share of p's commits that also changed q; big commits count less
                        out[q] += 1 / (r + 1) / (len(shas) + 2) / math.log2(1 + len(self._files[s]))
        return out

    def _issues(self, text, ranked, arch, hide):
        out = defaultdict(float)
        for n, score in self.kb.search_issues(text, k=20, exclude=hide):
            files = {q for s in self.kb.issue_commits.get(n, ()) if s in self._files and not self._hidden(s, hide)
                     for q in self._files[s]}
            for q in files:
                out[q] += score / math.sqrt(len(files))
        return out

    def _commits(self, text, ranked, arch, hide):
        out = defaultdict(float)
        for s, score in self._messages.search(tokenize(text), 60):
            if not self._hidden(s, hide):
                for q in self._files[s]:
                    out[q] += score / math.sqrt(len(self._files[s]))
        return out

    def _imports(self, text, ranked, arch, hide):
        out = defaultdict(float)
        if arch is None:
            return out
        importers = defaultdict(set)
        for a, bs in arch.edges.items():
            for b in bs:
                importers[b].add(a)
        for r, p in enumerate(ranked):
            for near in (arch.edges.get(p, set()), importers[p]):
                for q in near:       # a file with hundreds of importers says little about each of them
                    out[q] += 1 / (r + 1) / math.sqrt(len(near))
        return out

    def suggest(self, text, ranked, code, arch=None, hide=(), k=4, used=USED):
        """-> ([k paths], {source: [paths]}). Only source files that exist at T and are not candidates already."""
        self.refresh()
        hide, have, by_source, merged = set(hide), set(ranked), {}, defaultdict(float)
        for name in SOURCES:
            scores = getattr(self, "_" + name)(text, ranked, arch, hide)
            files = [p for p in sorted(scores, key=lambda p: (-scores[p], p))
                     if p not in have and is_source(p) and code.exists(p)][:DEPTH]
            by_source[name] = files
            for r, p in enumerate(files if name in used else ()):
                merged[p] += 1 / (RRF + r + 1)
        return sorted(merged, key=lambda p: (-merged[p], p))[:k], by_source
