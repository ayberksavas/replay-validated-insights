"""Oracle: sees the FULL history and labels what *actually* happened in (T, T+window].
Never imported by predictors."""
import re
from functools import lru_cache
from .store import connect
from .gitutil import run_git, require_repo, szz_introducers

FIX_RE = re.compile(r"\b(fix(e[sd])?|bug(fix)?|hotfix|regression|resolve[sd]?|patch)\b", re.I)
DUP_RE = re.compile(r"duplicate\s+of\s+#(\d+)|dup(licate)?\s*(of)?:?\s*#(\d+)", re.I)
DAY = 86400

# strict labels (docs/GROUND_TRUTH.md): matched against a commit's subject line
NOT_A_FIX = re.compile(r"\b(?:(?i:code style|style (?:fix|check)\w*|typos?|spelling|flake8|pep ?8|lint(?:ing)?|formatting|"
                       r"reformat\w*|docstrings?|docs?|documentation|change ?log|workflows?|jenkins|github actions?|"
                       r"readthedocs)|CI)\b")
MECHANICAL = re.compile(r"\b(code style|spelling|typos?|flake8|pep ?8|lint(ing)?|formatting|reformat\w*|(run|apply) (black|isort))\b", re.I)
SOURCE_RE = re.compile(r"\.(py|pyx|pxd|c|h|cc|cpp|hpp|js|jsx|ts|tsx|go|rs|java|kt|rb|php|swift|cs|scala|sh|f|f90)$", re.I)
MAX_SOURCE_FILES = 50
LABELS = ("keyword", "strict", "named")
# named labels: a later message says which commit caused the bug
NAMED_RE = re.compile(r"(?:\b(?:regression|bug|crash|broken|introduced|error)\b[^.\n]{0,60}?\b(?:in|by|since|after)"      # Regression in <sha>
                      r"|\b(?:bug ?fix(?:es)?|fix(?:es)?)(?::|\s+for|\s+of)?)\s+"          # Fixes: <sha>, bugfix for <sha>
                      r"(?:commit\s+|rev(?:ision)?\s+)?\[?([0-9a-f]{7,40})\b", re.I)      # not "Fixed in <sha>": that is the fix


class Oracle:
    def __init__(self, db_path: str, repo: str, szz: str = "basic", labels: str = "keyword"):
        """labels: keyword, strict or named (docs/GROUND_TRUTH.md).
        szz: basic (blame of the lines a fix changed) or meta (meta-change-aware: skips commits that only
        reformatted or moved the code and follows moved lines; see gitutil.szz_introducers)."""
        require_repo(repo)
        if szz not in ("basic", "meta"):
            raise ValueError(f"szz must be basic or meta, got {szz!r}")
        if labels not in LABELS:
            raise ValueError(f"labels must be one of {LABELS}; got {labels!r}")
        self.db, self.repo, self.szz, self.labels = connect(db_path), repo, szz, labels
        self._szz_cache = {}

    def _git(self, *a):
        return run_git(self.repo, *a)

    # ---- bug-fix commits & SZZ ----
    def fix_commits(self, t0, t1):
        rows = self.db.execute("SELECT * FROM commits WHERE ts>? AND ts<=?", (t0, t1)).fetchall()
        closers = {r[0] for r in self.db.execute(
            "SELECT e.data FROM issue_events e JOIN issue_events l ON l.number=e.number AND l.type='labeled' "
            "WHERE e.type='closed' AND l.data LIKE '%bug%'")}
        import json
        closers = {json.loads(d).get("commit_id") for d in closers}
        out = [r for r in rows if FIX_RE.search(r["message"].split("\n")[0]) or r["sha"] in closers]
        if self.labels == "strict":
            out = [r for r in out if r["sha"] in closers or
                   (not NOT_A_FIX.search(r["message"].split("\n")[0]) and self._source_files(r["sha"]))]
        return out

    def _source_files(self, sha) -> int:
        return sum(1 for r in self.db.execute("SELECT path FROM commit_files WHERE sha=? AND is_test=0 AND is_doc=0", (sha,))
                   if SOURCE_RE.search(r["path"]))

    def _mechanical(self, sha) -> bool:
        r = self.db.execute("SELECT message FROM commits WHERE sha=?", (sha,)).fetchone()
        return bool(r and MECHANICAL.search(r["message"].split("\n")[0])) or self._source_files(sha) > MAX_SOURCE_FILES

    def introducers(self, fix_sha):
        """SZZ: blame the lines a fix deleted/changed in the parent revision."""
        if fix_sha not in self._szz_cache:
            self._szz_cache[fix_sha] = szz_introducers(self.repo, fix_sha, meta=self.szz == "meta")
        return self._szz_cache[fix_sha]

    def buggy_commits(self, T, window_days):
        """{introducing_sha: earliest fix ts} for fixes landing in (T, T+window]."""
        if self.labels == "named":
            return self.named_culprits(T, T + window_days * DAY)
        res = {}
        for fx in self.fix_commits(T, T + window_days * DAY):
            for s in self.introducers(fx["sha"]):
                if self.labels == "strict" and self._mechanical(s):
                    continue
                res[s] = min(res.get(s, 1 << 60), fx["ts"])
        return res

    def named_culprits(self, t0, t1):
        """{culprit sha: earliest ts} for commits in (t0, t1] whose message names an earlier commit as the cause of a bug.
        No blame, so no bias toward large commits; only useful where developers write it down (Django does)."""
        res = {}
        for c in self.db.execute("SELECT ts, message FROM commits WHERE ts>? AND ts<=? ORDER BY ts", (t0, t1)):
            for m in NAMED_RE.finditer((c["message"] or "").replace("\n", " ")):
                hit = self.db.execute("SELECT sha FROM commits WHERE sha>=? AND sha<? AND ts<?",
                                      (m.group(1).lower(), m.group(1).lower() + "g", c["ts"])).fetchall()
                if len(hit) == 1:
                    res.setdefault(hit[0]["sha"], c["ts"])
        return res

    # ---- Output 2 ----
    def untested_later_covered(self, T, window_days, candidates):
        """candidates w/o test changes, later covered by a test commit touching same stem or a bug fix on same files."""
        t1 = T + window_days * DAY
        later = self.db.execute("SELECT c.sha,c.ts,f.path,f.is_test FROM commits c JOIN commit_files f ON f.sha=c.sha "
                                "WHERE c.ts>? AND c.ts<=?", (T, t1)).fetchall()
        fixes = {r["sha"] for r in self.fix_commits(T, t1)}
        res = {}
        for sha in candidates:
            files = self.db.execute("SELECT path,is_test FROM commit_files WHERE sha=?", (sha,)).fetchall()
            if any(f["is_test"] for f in files) or not files:
                continue
            src = {f["path"] for f in files if not f["is_test"]}
            stems = {re.sub(r"\.[^.]+$", "", p.rsplit("/", 1)[-1]) for p in src}
            for r in later:
                stem = re.sub(r"(^test_|_test$|\.test$|\.spec$)", "", re.sub(r"\.[^.]+$", "", r["path"].rsplit("/", 1)[-1]))
                if (r["is_test"] and any(s and s in stem for s in stems)) or (r["sha"] in fixes and r["path"] in src):
                    res[sha] = min(res.get(sha, 1 << 60), r["ts"])
        return res

    # ---- Output 3 ----
    def duplicates_of(self, number):
        """Issue numbers this issue was later declared duplicate of / explicitly linked to."""
        targets = set()
        for c in self.db.execute("SELECT body FROM comments WHERE number=?", (number,)):
            for m in DUP_RE.finditer(c["body"] or ""):
                targets.add(int(m.group(1) or m.group(4)))
        body = self.db.execute("SELECT body FROM issues WHERE number=?", (number,)).fetchone()
        for m in DUP_RE.finditer(body["body"] or "" if body else ""):
            targets.add(int(m.group(1) or m.group(4)))
        targets.discard(number)
        return targets
