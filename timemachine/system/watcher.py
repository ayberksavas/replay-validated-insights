"""Watcher: what each commit changed in the system, kept as a state log (runs in the sandbox).

For every commit the time machine releases, the Watcher asks the host for its diff (the host refuses
commits after T) and turns it into a change record: the files it touched by kind (code, test, doc,
config, dependency, CI), the top-level symbols it added, removed or modified, the public API it
changed and the dependency lines it added or removed. Records are kept in commit order, so the log
answers "what did the system look like after commit X, and what did X change?".

Cost control: commits older than `detail_days` before the first step get a light record from the
numstat alone (no diff request), so the first step on a large repo does not fetch every diff ever
made; diffs are also cut at `max_diff_chars`.
"""
import re
from collections import Counter, defaultdict

from ..kb.code import TEST_RE, DOC_RE
from ..kb.events import COMMIT

DAY = 86400
DEP_RE = re.compile(r"(^|/)(requirements[^/]*\.(txt|in)|pyproject\.toml|setup\.py|setup\.cfg|Pipfile(\.lock)?|poetry\.lock|"
                    r"uv\.lock|package(-lock)?\.json|yarn\.lock|pnpm-lock\.yaml|go\.(mod|sum)|Cargo\.(toml|lock)|"
                    r"Gemfile(\.lock)?|pom\.xml|build\.gradle(\.kts)?)$", re.I)
CI_RE = re.compile(r"(^|/)(\.github/|\.gitlab-ci|\.circleci/|azure-pipelines|\.travis\.yml$|tox\.ini$|noxfile\.py$|"
                   r"Makefile$|Dockerfile|\.pre-commit-config\.yaml$)", re.I)
CONFIG_RE = re.compile(r"\.(toml|ya?ml|cfg|ini|json)$|(^|/)\.[\w.-]+rc$", re.I)
# a definition line in a diff: Python, JS/TS, Go, Rust, Java-like; group 1 = indentation, 2 = name, 3 = rest
DEF_RE = re.compile(r"^(\s*)(?:export\s+(?:default\s+)?)?(?:async\s+)?(?:def|class|function|func|fn|interface|struct)\s+"
                    r"(?:\([^)]*\)\s*)?([A-Za-z_]\w*)(.*)$")
HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@ ?(.*)$")
CTX_NAME_RE = re.compile(r"(?:def|class|function|func|fn)\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)")
REQ_LINE_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9_.\-]*(?:\[[\w,.\-]+\])?\s*(?:[<>=!~]=?\s*[\w.*+\-]+\s*,?\s*)*)(?:;.*)?(?:#.*)?$")
QUOTED_REQ_RE = re.compile(r"^[\"']([A-Za-z0-9][A-Za-z0-9_.\-]*(?:\[[\w,.\-]+\])?\s*(?:[<>=!~]=?[^\"';]*)?)(?:;[^\"']*)?[\"'],?$")
# quoted strings in pyproject/setup files that are not requirements: tox envs, file names, classifiers
NOT_A_REQ_RE = re.compile(r"^(py\d|pypy\d)|\.(md|rst|txt|cfg|toml|py|json|ya?ml|ini)$|::|^(src|tests?|docs?)$", re.I)
NPM_LINE_RE =re.compile(r"^\"((?:@[\w.\-]+/)?[\w.\-]+\"\s*:\s*\"[\^~<>=]*\d[^\"]*)\",?$")


def path_kind(path: str) -> str:
    if TEST_RE.search(path):
        return "test"
    if DEP_RE.search(path):
        return "dep"
    if CI_RE.search(path):
        return "ci"
    if DOC_RE.search(path):
        return "doc"
    if CONFIG_RE.search(path):
        return "config"
    return "code"


def component(path: str) -> str:
    """The directory a file lives in, without a leading src/ or lib/: the unit the wiki and the
    systemic detectors talk about (a package in Python, a folder elsewhere)."""
    parts = path.split("/")[:-1]
    if parts and parts[0] in ("src", "lib"):
        parts = parts[1:]
    return "/".join(parts) or "(root)"


def parse_diff(text: str) -> dict:
    """`git show --format= -U3` output -> {path: {added_defs, removed_defs, touched, plus, minus}}.
    added/removed_defs map a top-level name to its signature line; touched = names whose body changed
    (from hunk headers and changed definition lines); plus/minus = changed lines (dependency files)."""
    files, cur = {}, None
    for line in text.splitlines():
        if line.startswith("diff --git "):
            m = re.match(r"diff --git a/(.+?) b/(.+)$", line)
            cur = files.setdefault(m.group(2), {"added_defs": {}, "removed_defs": {}, "touched": set(),
                                                "plus": [], "minus": []}) if m else None
            continue
        if cur is None or line.startswith(("+++", "---", "index ", "new file", "deleted file", "similarity", "rename ")):
            continue
        h = HUNK_RE.match(line)
        if h:
            n = CTX_NAME_RE.search(h.group(1))
            if n:
                cur["touched"].add(n.group(1))
            continue
        if not line or line[0] not in "+-":
            continue
        body = line[1:]
        (cur["plus"] if line[0] == "+" else cur["minus"]).append(body)
        d = DEF_RE.match(body)
        if d:
            name, sig = d.group(2), body.strip()
            if len(d.group(1).expandtabs(4)) == 0:          # top level only: methods are covered by their class
                (cur["added_defs"] if line[0] == "+" else cur["removed_defs"])[name] = sig[:160]
            cur["touched"].add(name)
    return files


def _deps(path, lines):
    """Requirement lines from a dependency file. Lock files count as a dependency change but are not
    itemised (too noisy)."""
    name = path.rsplit("/", 1)[-1].lower()
    if "lock" in name or name.endswith(".sum"):
        return []
    out = []
    for l in lines:
        s = l.strip()
        if not s or s.startswith(("#", "//")):
            continue
        if name.endswith((".txt", ".in")):
            m = REQ_LINE_RE.match(s)
        elif name == "package.json":
            m = NPM_LINE_RE.match(s)
        else:   # pyproject.toml, setup.py, setup.cfg, Pipfile, Cargo.toml, ...: quoted requirement strings
            m = QUOTED_REQ_RE.match(s)
        if m:
            req = re.sub(r"\s+", "", m.group(1))[:80]
            if not NOT_A_REQ_RE.search(req):
                out.append(req)
    return out


class Watcher:
    def __init__(self, detail_days=365, max_diff_chars=200_000, max_symbols=40):
        self.detail_days, self.max_diff_chars, self.max_symbols = detail_days, max_diff_chars, max_symbols
        self.detail_since = None              # set at the first step: first T - detail_days
        self.records, self.order = {}, []     # sha -> record, in release order
        self.by_component = defaultdict(list) # component -> [sha]
        self.stats = Counter()

    def observe(self, view, events, kb, as_of) -> list[dict]:
        """Records for the commits released in this step (and only those)."""
        if self.detail_since is None:
            self.detail_since = as_of - self.detail_days * DAY
        new = []
        for e in events:
            if e["kind"] != COMMIT or e["row"][0] in self.records:
                continue
            sha, ts, _ats, author, message, _parents = e["row"]
            rec = self._record(view, kb, sha, ts, author, message, e["files"])
            self.records[sha] = rec
            self.order.append(sha)
            for c in rec["components"]:
                self.by_component[c].append(sha)
            new.append(rec)
        # a commit can become a known fix later (a bug label arrives after it closed the issue)
        for sha in self.order[-2000:]:
            self.records[sha]["is_fix"] = kb.is_fix(sha)
        return new

    def _record(self, view, kb, sha, ts, author, message, numstat):
        files = [{"path": f[0], "kind": path_kind(f[0]), "added": f[1] or 0, "deleted": f[2] or 0} for f in numstat]
        rec = {"sha": sha, "ts": ts, "author": author, "subject": message.split("\n")[0][:200],
               "is_fix": kb.is_fix(sha), "refs": sorted(kb.commit_refs.get(sha, ())), "files": files,
               "kinds": dict(Counter(f["kind"] for f in files)),
               "components": sorted({component(f["path"]) for f in files if f["kind"] == "code"}),
               "symbols": {"added": [], "removed": [], "modified": []}, "api": [], "deps": {"added": [], "removed": []},
               "detail": "numstat"}
        if ts < self.detail_since or not files:
            self.stats["light_records"] += 1
            return rec
        try:
            diff = view.diff(sha)
        except Exception:  # noqa: BLE001 - the host refused or git failed: keep the light record
            self.stats["diff_errors"] += 1
            return rec
        self.stats["diffs"] += 1
        self.stats["diff_chars"] += min(len(diff), self.max_diff_chars)
        parsed = parse_diff(diff[: self.max_diff_chars])
        kinds = {f["path"]: f["kind"] for f in files}
        sym = rec["symbols"]
        for path, p in parsed.items():
            kind = kinds.get(path) or path_kind(path)
            if kind == "dep":
                rec["deps"]["added"] += _deps(path, p["plus"])
                rec["deps"]["removed"] += _deps(path, p["minus"])
                continue
            if kind != "code":
                continue
            added, removed = p["added_defs"], p["removed_defs"]
            for name in sorted(set(added) - set(removed)):
                sym["added"].append(f"{path}::{name}")
            for name in sorted(set(removed) - set(added)):
                sym["removed"].append(f"{path}::{name}")
                if not name.startswith("_"):
                    rec["api"].append({"symbol": f"{path}::{name}", "change": "removed", "old": removed[name]})
            for name in sorted(set(added) & set(removed)):
                if added[name] != removed[name] and not name.startswith("_"):
                    rec["api"].append({"symbol": f"{path}::{name}", "change": "signature", "old": removed[name], "new": added[name]})
            for name in sorted(p["touched"] - set(added) - set(removed)):
                sym["modified"].append(f"{path}::{name}")
        for k in sym:
            sym[k] = sym[k][: self.max_symbols]
        rec["api"] = rec["api"][:20]
        # the same requirement line removed and re-added with another pin is a version change, not two changes
        both = set(rec["deps"]["added"]) & set(rec["deps"]["removed"])
        rec["deps"] = {k: [d for d in v if d not in both][:20] for k, v in rec["deps"].items()}
        rec["detail"] = "diff"
        return rec

    # ---- queries ----
    def recent(self, n=10) -> list[dict]:
        return [self.records[s] for s in self.order[-n:]][::-1]

    def window(self, since: int) -> list[dict]:
        out = []
        for s in reversed(self.order):
            r = self.records[s]
            if r["ts"] < since:
                break
            out.append(r)
        return out[::-1]

    @staticmethod
    def describe(rec) -> str:
        """One line: what the commit did to the system."""
        bits = []
        k = rec["kinds"]
        bits.append(", ".join(f"{v} {n}" for n, v in sorted(k.items())) or "no files")
        s = rec["symbols"]
        if s["added"]:
            bits.append("+" + ", ".join(x.split("::")[1] for x in s["added"][:4]) + ("..." if len(s["added"]) > 4 else ""))
        if s["removed"]:
            bits.append("-" + ", ".join(x.split("::")[1] for x in s["removed"][:4]))
        if s["modified"]:
            bits.append("~" + ", ".join(x.split("::")[1] for x in s["modified"][:4]) + ("..." if len(s["modified"]) > 4 else ""))
        if rec["api"]:
            bits.append(f"API: {len(rec['api'])} change(s)")
        if rec["deps"]["added"] or rec["deps"]["removed"]:
            bits.append("deps: " + ", ".join(["+" + d for d in rec["deps"]["added"][:3]] + ["-" + d for d in rec["deps"]["removed"][:3]]))
        return "; ".join(bits)

    def summary(self) -> dict:
        return {"records": len(self.records), "components": len(self.by_component), **dict(self.stats)}
