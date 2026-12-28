"""Knowledge-base predictors without an LLM. These are the strong baselines the LLM agent must beat.
Weights are hand-set (just-in-time defect prediction style: size, spread, bug-prone files, author experience)."""
import math
import random
import re
from bisect import bisect_left, bisect_right
from .kb import KnowledgeBase
from .kb.bm25 import BM25, tokenize
from .kb.bug_weights import WEIGHTS
from .kb.change_facts import change_facts
from .kb.links import refs
from .predictor import Flag, Predictor, task_text

L = math.log1p


class KBLearned(Predictor):
    """The knowledge base without an LLM, at its strongest: the detailed facts (function-level history, the bug
    records and similar past bugs, evidence) combined by a model learned at every step on commits whose outcome is
    known at T (kb/learn.py). Until enough outcomes are known it ranks like kb_heuristic. The fair baseline for
    claude_insight --scorer learned, which uses the same model with Claude's judgments added."""
    name = "kb_learned"

    def __init__(self, window_days=180, min_pos=5, l2=1.0):
        from .kb.bugs import DeepKB
        from .kb.learn import KB_FEATURES, LearnedRisk
        self.base = KBHeuristic()
        self.deep = DeepKB()
        self.learned = LearnedRisk(self.deep, KB_FEATURES, window_days=window_days, min_pos=min_pos, l2=l2)
        self.stats = self.learned.stats

    def risky_commits(self, view, candidates):
        kb = self.base.kb(view)
        p = self.learned.rank(view, kb, candidates)
        self.stats["bugkb"] = self.deep.bugs.summary()
        if p is None:
            return self.base.risky_commits(view, candidates)
        return [Flag(c["sha"], p.get(c["sha"], -1.0)) for c in candidates]

    def missing_tests(self, view, candidates):
        return self.base.missing_tests(view, candidates)

    def similar_issues(self, view, issue, k):
        return self.base.similar_issues(view, issue, k)

    def predict_change(self, view, task, k):
        return self.base.predict_change(view, task, k)


class KBHeuristic(Predictor):
    name = "kb_heuristic"

    def __init__(self):
        self._cache = (None, None)

    def kb(self, view) -> KnowledgeBase:
        live = getattr(view, "kb", None)          # sandbox: the worker keeps one KB, updated incrementally
        if live is not None:
            return live
        if self._cache[0] is not view:           # rebuild mode: one KB per TimeView (== per T)
            self._cache = (view, KnowledgeBase(view))
        return self._cache[1]

    @staticmethod
    def risk_score(f: dict) -> float:
        if f["docs_only"] or f["n_code_files"] == 0:
            return -10.0
        return (1.0 * L(f["lines"]) + 0.5 * L(f["n_code_files"]) + 1.0 * L(f["file_fixes"])
                + 0.3 * L(f["file_commits"]) - 0.3 * L(f["author_prior_commits"]))

    @staticmethod
    def tests_score(f: dict) -> float:
        return L(f["lines"]) + L(f["file_fixes"])

    @staticmethod
    def needs_tests_candidate(f: dict) -> bool:
        return not (f["touches_tests"] or f["docs_only"] or f["n_code_files"] == 0)

    def risky_commits(self, view, candidates):
        kb = self.kb(view)
        return [Flag(c["sha"], self.risk_score(kb.commit_features(c["sha"]))) for c in candidates]

    def missing_tests(self, view, candidates):
        kb, out = self.kb(view), []
        for c in candidates:
            f = kb.commit_features(c["sha"])
            if self.needs_tests_candidate(f):
                out.append(Flag(c["sha"], self.tests_score(f)))
        return out

    def similar_issues(self, view, issue, k):
        kb = self.kb(view)
        text = f"{issue['title']} {issue['body'] or ''}"
        hits = dict(kb.search_issues(text, k=k * 3, exclude={issue["number"]}))
        top = max(hits.values(), default=0.0)
        known = {i["number"] for i in view.issues(is_pr=False)}
        for n in refs(text) & known - {issue["number"]}:   # explicitly mentioned past issues rank first
            hits[n] = top + 1.0 + hits.get(n, 0.0)
        return [Flag(n, s) for n, s in sorted(hits.items(), key=lambda x: -x[1])[:k]]

    @staticmethod
    def _code_scores(view, task, k):
        """BM25 from the task's words to the code as of T, plus a boost for a file the task names. No history."""
        text = task_text(task)
        hits = dict(view.code.search(text, k=max(k, 20)))
        low = text.lower()
        for p in view.code.files():
            stem = p.rsplit("/", 1)[-1].rsplit(".", 1)[0].lower()
            if len(stem) >= 5 and stem != "__init__" and re.search(r"\b" + re.escape(stem) + r"\b", low):
                hits[p] = hits.get(p, 0.0) + 3.0
        return hits

    def code_shortlist(self, view, task, k) -> list[str]:
        """The files a plain search of the code finds: what the arms of `tm kbcompare` all start from."""
        hits = self._code_scores(view, task, k)
        return sorted(hits, key=lambda p: (-hits[p], p))[:k]

    def predict_change(self, view, task, k):
        score = self.change_scores(view, task, k)
        return {"files": sorted(score, key=lambda p: (-score[p], p))[:k]}

    def change_scores(self, view, task, k):
        """Where will the change land? BM25 from the task's words to the code as of T (paths weigh 3x),
        a file named in the task first, earlier bug fixes on a file as a tie-breaker."""
        kb, hits = self.kb(view), self._code_scores(view, task, k)
        return {p: s + 0.3 * L(kb.file_stats(p)["fixes"]) for p, s in hits.items()}


def mean_ranks(values):
    """Each value's place among all of them, 0 to 1 (ties share the middle)."""
    order = sorted(values)
    return [(bisect_left(order, v) + bisect_right(order, v)) / 2 / len(order) for v in values]


class KBChange(KBHeuristic):
    """Risky commits from the shape of the change, with weights learned on past bugs instead of set by hand.
    Learned on Django commits before 2019, where the bug is known without blame: a later commit names the culprit
    ("Regression in <sha>"). Each fact is a place among the step's candidates, so nothing drifts as a repository ages and
    the weights carry over to other repositories. How often a file was changed or fixed is left out on purpose: it
    predicted bugs in Django until 2019 and not after (docs/BUG_FINDING.md)."""
    name = "kb_change"
    WEIGHTS = {"lines": 0.42, "added": 0.5, "rewritten": -0.09, "test_lines": 0.4, "code_files": 0.32}

    @staticmethod
    def facts(files):
        """The five facts of one commit, or None when it changes no code."""
        code = [f for f in files if not f["is_test"] and not f["is_doc"]]
        added, deleted = sum(f["added"] or 0 for f in code), sum(f["deleted"] or 0 for f in code)
        if not added + deleted:
            return None
        return {"lines": added + deleted, "added": added, "rewritten": deleted / (added + deleted), "code_files": len(code),
                "test_lines": sum((f["added"] or 0) + (f["deleted"] or 0) for f in files if f["is_test"])}

    @classmethod
    def scores(cls, facts):
        """{sha: score} from {sha: facts}; only the order means something."""
        out = dict.fromkeys(facts, 0.0)
        for name, w in cls.WEIGHTS.items():
            for sha, r in zip(facts, mean_ranks([f[name] for f in facts.values()])):
                out[sha] += w * r
        return out

    def risky_commits(self, view, candidates):
        kb = self.kb(view)
        facts = {c["sha"]: self.facts(kb.commit_files(c["sha"])) for c in candidates}
        got = self.scores({s: f for s, f in facts.items() if f})
        return [Flag(s, got.get(s, -10.0)) for s in facts]


class KBBugs(KBHeuristic):
    """Risky commits as learned from 878 past bugs of five projects whose developers named the commit at fault
    (timemachine/learnbugs.py). Starts from commit size and adds what the change looks like (kb/change_facts.py). Every
    fact is a place among the step's candidates, so the weights carry over to a project the model never saw."""
    name = "kb_bugs"

    def __init__(self):
        super().__init__()
        self._seen = {}                         # sha -> facts; a commit never changes

    @staticmethod
    def ranks(facts):
        """{sha: {fact: place among the candidates, -0.5 to 0.5}} from {sha: facts}; `size_curve` bends the size effect."""
        out = {s: {} for s in facts}
        for name in next(iter(facts.values()), {}):
            for s, r in zip(facts, mean_ranks([f[name] for f in facts.values()])):
                out[s][name] = r - 0.5
        for r in out.values():
            r["size_curve"] = r["lines"] ** 2
        return out

    @staticmethod
    def score(ranks, weights):
        return sum(w * ranks[k] for k, w in weights.items())

    def risky_commits(self, view, candidates):
        kb, facts = self.kb(view), {}
        for c in candidates:
            sha = c["sha"]
            size = KBChange.facts(kb.commit_files(sha))
            if size:
                if sha not in self._seen:
                    self._seen[sha] = {"lines": size["lines"], **change_facts(kb.commit(sha)["message"], view.diff(sha))}
                facts[sha] = self._seen[sha]
        got = {s: self.score(r, WEIGHTS) for s, r in self.ranks(facts).items()}
        return [Flag(c["sha"], got.get(c["sha"], -100.0)) for c in candidates]


class KBHistory(KBHeuristic):
    """Next change from what similar past work changed. Every released commit is a document (its message plus the
    title and text of the issues and pull requests it names) that points at the code files it changed. The task's words
    find the most similar past commits, and their files get votes. The votes are added to kb_heuristic's match of the
    words against the code. `weight` was chosen on the earliest 40% of the python-on-whales tasks (docs/NEXT_CHANGE.md)."""
    name = "kb_history"

    def __init__(self, neighbours=20, max_files=15, weight=0.5, placebo=False):
        """placebo: every past commit points at the files of another, randomly drawn past commit. Files keep how often
        they changed, but the link between words and files is broken: what is left is a preference for busy files."""
        super().__init__()
        self.placebo = placebo
        self.neighbours, self.max_files, self.weight = neighbours, max_files, weight
        self._docs, self._done, self._of = BM25(), 0, None

    def _index(self, kb):
        if self._of is not kb:                  # another KB (rebuild mode): start over
            self._docs, self._done, self._of = BM25(), 0, kb
        shas = list(kb._commits)
        for sha in shas[self._done:]:
            files = [f for f in kb.commit_files(sha) if not f["is_test"] and not f["is_doc"]]
            if not 0 < len(files) <= self.max_files:        # sweeping changes say nothing about one topic
                continue
            message = kb.commit(sha)["message"] or ""
            texts = [message.split("\n")[0], message]
            for n in sorted(kb.commit_refs[sha]):
                if n in kb.issues:
                    texts += [kb.issues[n]["title"] or "", kb.issues[n]["body"][:1500]]
            self._docs.add(sha, tokenize("\n".join(texts)))
        self._done = len(shas)

    def votes(self, view, task):
        """{file: votes}: each similar past commit shares its similarity among the files it changed."""
        kb, out = self.kb(view), {}
        self._index(kb)
        shas = list(self._docs.tf)
        for sha, sim in self._docs.search(tokenize(task_text(task)), self.neighbours):
            if self.placebo:
                sha = random.Random(sha).choice(shas)
            files = [f["path"] for f in kb.commit_files(sha) if not f["is_test"] and not f["is_doc"]]
            for p in files:
                if view.code.exists(p):
                    out[p] = out.get(p, 0.0) + sim / math.sqrt(len(files))
        return out

    def change_scores(self, view, task, k):
        code, past = super().change_scores(view, task, k), self.votes(view, task)
        a, b = max(code.values(), default=0) or 1.0, max(past.values(), default=0) or 1.0
        return {p: code.get(p, 0.0) / a + self.weight * past.get(p, 0.0) / b for p in code.keys() | past.keys()}


class LargestChange(KBHeuristic):
    """Size alone: the commit that changed the most code lines first. The simplest baseline to beat; a commit
    that wrote more lines is also more likely to be blamed by a later fix."""
    name = "largest_change"

    @staticmethod
    def risk_score(f: dict) -> float:
        return -10.0 if f["docs_only"] or f["n_code_files"] == 0 else float(f["lines"])

    @staticmethod
    def tests_score(f: dict) -> float:
        return float(f["lines"])
