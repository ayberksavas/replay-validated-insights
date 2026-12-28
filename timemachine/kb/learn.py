"""Learned risk scorer (runs in the sandbox): at every step it learns how much each fact predicts a bug in THIS
repository, from commits whose outcome is already known at T, and scores the new candidates with it.

- Every candidate commit is logged once, with its facts as they were when it was first reviewed (time t): numbers
  from the KnowledgeBase, the BugKB and the evidence (kb/bugs.py, kb/evidence.py) and, for claude_insight, Claude's
  structured judgment of it.
- A logged commit becomes a training example once its outcome window has closed: t <= T - window. Its label is the
  oracle's rule seen from inside the sandbox: a bug fix released in (t, t + window] traces back to it (SZZ, answered
  by the host for released fixes only). Everything used is <= T, so nothing leaks.
- A small L2-regularised logistic regression (pure Python, Newton's method; no third-party packages exist in the
  sandbox) is refitted whenever new examples close. Until there are enough positive and negative examples the
  caller falls back to its own ordering.
The same scorer runs without Claude (kb_learned) and with Claude's judgments as extra inputs (claude_insight
--scorer learned): the difference between the two is what Claude adds on top of the knowledge base.
"""
import math
from collections import Counter

DAY = 86400
L = math.log1p
KB_FEATURES = ("lines", "code_files", "file_commits", "file_fixes", "author_exp", "touches_tests", "is_fix",
               "func_fixes", "func_bugs", "n_funcs", "density", "author_bug_rate", "similar_bug", "traced",
               "missing_partner", "pr_comments", "has_pr", "bug_issue")
LLM_FEATURES = ("llm_reviewed", "llm_defect", "llm_needs_tests", "kind_mechanical", "kind_refactor", "kind_bugfix",
                "kind_feature", "kind_tests_docs", "llm_areas", "llm_incomplete", "llm_resembles")


def kb_features(view, kb, deep, sha) -> dict:
    """The knowledge base's facts about one commit, as numbers (log-scaled counts)."""
    f = kb.commit_features(sha)
    files = kb.commit_files(sha)
    if deep.ev.facts_at.get(sha) != view.as_of:            # not computed in this step yet (no packet was built)
        code = [x["path"] for x in files if not x["is_test"] and not x["is_doc"]]
        deep.ev.lines(view, kb, sha, code, [x["path"] for x in files], bugkb=deep.bugs)
    e = deep.ev.facts[sha]
    return {"lines": L(f["lines"]), "code_files": L(f["n_code_files"]), "file_commits": L(f["file_commits"]),
            "file_fixes": L(f["file_fixes"]), "author_exp": L(f["author_prior_commits"]),
            "touches_tests": float(f["touches_tests"]), "is_fix": float(f["is_fix"]),
            "func_fixes": L(e["func_fixes"]), "func_bugs": L(e["func_bugs"]), "n_funcs": L(e["n_funcs"]),
            "density": L(e["density"]), "author_bug_rate": deep.bugs.author_rate(kb.commit(sha)["author"], kb),
            "similar_bug": L(e["similar_top"]), "traced": float(e["traced"] > 0), "missing_partner": float(e["missing"]),
            "pr_comments": L(max(0, e["pr_comments"])), "has_pr": float(e["pr_comments"] >= 0),
            "bug_issue": float(e["bug_issue"])}


def llm_features(r) -> dict:
    """Claude's structured judgment of one commit as numbers; all zero (and llm_reviewed 0) when it was not reviewed."""
    if not r:
        return {k: 0.0 for k in LLM_FEATURES}
    kind = r.get("kind") or ""
    return {"llm_reviewed": 1.0, "llm_defect": r.get("risk", 0) / 100, "llm_needs_tests": r.get("needs_tests", 0) / 100,
            "kind_mechanical": float(kind == "mechanical"), "kind_refactor": float(kind == "refactor"),
            "kind_bugfix": float(kind == "bugfix"), "kind_feature": float(kind == "feature"),
            "kind_tests_docs": float(kind == "tests_docs"), "llm_areas": min(3, len(r.get("areas") or ())) / 3,
            "llm_incomplete": float(bool(r.get("incomplete"))), "llm_resembles": float(bool(r.get("resembles")))}


def _solve(a, b):
    """Gauss-Jordan with partial pivoting for the small (k+1)x(k+1) Newton system."""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(m[r][c]))
        m[c], m[p] = m[p], m[c]
        piv = m[c][c] or 1e-12
        for j in range(c, n + 1):
            m[c][j] /= piv
        for r in range(n):
            if r != c and m[r][c]:
                f = m[r][c]
                for j in range(c, n + 1):
                    m[r][j] -= f * m[c][j]
    return [m[i][n] for i in range(n)]


def _sig(z):
    return 1 / (1 + math.exp(-z)) if z >= 0 else math.exp(z) / (1 + math.exp(z))


class Logistic:
    def __init__(self, l2=1.0, iters=30, tol=1e-7):
        self.l2, self.iters, self.tol = l2, iters, tol
        self.w, self.mu, self.sd = None, None, None

    def fit(self, X, y):
        k = len(X[0])
        n = len(X)
        self.mu = [sum(r[j] for r in X) / n for j in range(k)]
        self.sd = [math.sqrt(sum((r[j] - self.mu[j]) ** 2 for r in X) / n) or 1.0 for j in range(k)]
        Z = [[(r[j] - self.mu[j]) / self.sd[j] for j in range(k)] + [1.0] for r in X]
        w = [0.0] * (k + 1)
        for _ in range(self.iters):
            g = [self.l2 * w[j] if j < k else 0.0 for j in range(k + 1)]
            h = [[(self.l2 if (i == j and i < k) else 0.0) for j in range(k + 1)] for i in range(k + 1)]
            for z, yi in zip(Z, y):
                p = _sig(sum(a * b for a, b in zip(z, w)))
                d, s = p - yi, p * (1 - p)
                for i in range(k + 1):
                    if z[i]:
                        g[i] += d * z[i]
                        hz = s * z[i]
                        hi = h[i]
                        for j in range(i, k + 1):
                            hi[j] += hz * z[j]
            for i in range(k + 1):
                for j in range(i):
                    h[i][j] = h[j][i]
            step = _solve(h, g)
            w = [a - b for a, b in zip(w, step)]
            if max(abs(s) for s in step) < self.tol:
                break
        self.w = w
        return self

    def predict(self, x):
        z = [(x[j] - self.mu[j]) / self.sd[j] for j in range(len(x))] + [1.0]
        return _sig(sum(a * b for a, b in zip(z, self.w)))


class FeatureLog:
    """Each candidate's facts as they were when it was first reviewed. Private working state of the scorer."""

    def __init__(self):
        self.rows = {}                          # sha -> (first review time, facts)

    def add(self, sha, t, x):
        if sha not in self.rows:
            self.rows[sha] = (t, dict(x))

    def labeled(self, bugkb, as_of, window_days):
        """[(facts, 0/1)] for every logged commit whose window (t, t + window] has closed by as_of."""
        span = window_days * DAY
        out = []
        for sha, (t, x) in sorted(self.rows.items(), key=lambda kv: (kv[1][0], kv[0])):
            if t + span > as_of:
                continue
            out.append((x, int(any(t < b["ts"] <= t + span for b in bugkb.traced(sha)))))
        return out


class LearnedRisk:
    def __init__(self, deep, features=KB_FEATURES, window_days=180, min_pos=5, l2=1.0):
        self.deep, self.features = deep, tuple(features)
        self.window, self.min_pos, self.l2 = window_days, min_pos, l2
        self.log = FeatureLog()
        self.model, self._key = None, None
        self.stats = Counter()

    def rank(self, view, kb, candidates, llm=None):
        """{sha: learned bug probability} for the code commits among `candidates`, or None while there are too few
        closed examples to learn from. llm: {sha: Claude's review} to add as inputs (claude_insight)."""
        self.deep.refresh(view, kb)
        xs = {}
        for c in candidates:
            sha = c["sha"]
            f = kb.commit_features(sha)
            if f["docs_only"] or not f["n_code_files"]:
                continue
            x = kb_features(view, kb, self.deep, sha)
            if llm is not None:
                x.update(llm_features(llm.get(sha)))
            xs[sha] = x
            self.log.add(sha, view.as_of, x)
        data = self.log.labeled(self.deep.bugs, view.as_of, self.window)
        pos = sum(y for _, y in data)
        self.stats["examples"], self.stats["positives"] = len(data), pos
        if pos < self.min_pos or len(data) - pos < self.min_pos:
            self.stats["steps_fallback"] += 1
            return None
        if self._key != (len(data), pos):
            self.model = Logistic(self.l2).fit([[x.get(k, 0.0) for k in self.features] for x, _ in data],
                                               [y for _, y in data])
            self._key = (len(data), pos)
            self.stats["fits"] += 1
            self.stats["weights"] = {k: round(w, 3) for k, w in zip(self.features, self.model.w)}
        self.stats["steps_learned"] += 1
        return {sha: self.model.predict([x.get(k, 0.0) for k in self.features]) for sha, x in xs.items()}
