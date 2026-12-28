"""Shared git runner. Fails loudly: a missing clone or bad ref must never look like 'no data'."""
import os
import re
import subprocess


class GitError(RuntimeError):
    pass


def run_git(repo: str, *args: str) -> str:
    p = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if p.returncode:
        raise GitError(f"git {' '.join(args[:3])} failed in {repo!r}: {p.stderr.strip()[:300]}")
    return p.stdout


def require_repo(repo: str) -> None:
    """Raise early unless `repo` is itself a git clone. An empty dir inside another repo
    (e.g. data/<slug>/repo inside this project) must NOT resolve to the outer repo."""
    if not os.path.isdir(repo):
        raise GitError(f"clone not found: {repo!r}. Run `tm ingest <owner/repo>` first.")
    root = os.path.realpath(repo)
    p = subprocess.run(["git", "-C", root, "rev-parse", "--absolute-git-dir"], capture_output=True, text=True)
    gitdir = os.path.realpath(p.stdout.strip()) if p.returncode == 0 else None
    if gitdir not in (os.path.join(root, ".git"), root):
        raise GitError(f"{repo!r} is not a git clone (empty or inside another repo). Run `tm ingest <owner/repo>` first.")


SZZ_SKIP = re.compile(r"(^|/)tests?/|test_|_test\.|\.md$|\.rst$")
META_DROP = re.compile(r"[\s'\"`,()\[\]{};\\]+")
_META = {}


def is_meta_change(repo: str, sha: str) -> bool:
    """A commit that only reformats or moves code: once whitespace, quotes, commas and brackets are dropped, the
    code lines it removed are the lines it added (per file in order: a reflow or quote change; or as a multiset
    over all files: lines moved within or between files). Test and doc files are ignored."""
    key = (repo, sha)
    if key not in _META:
        _META[key] = _meta_change(repo, sha)
    return _META[key]


def _meta_change(repo, sha):
    try:
        diff = run_git(repo, "show", "--format=", "-U0", "--no-renames", "--no-color", sha)
    except GitError:
        return False
    files, path = {}, None
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            m = re.match(r"diff --git a/(.+?) b/(.+)$", line)
            path = m.group(2) if m and not SZZ_SKIP.search(m.group(2)) else None
            continue
        if path is None or line.startswith(("+++", "---")) or not line or line[0] not in "+-":
            continue
        body = META_DROP.sub("", line[1:])
        if body:
            files.setdefault(path, ([], []))[line[0] == "+"].append(body)
    removed = [l for r, _ in files.values() for l in r]
    added = [l for _, a in files.values() for l in a]
    if not removed or not added:
        return False
    return all("".join(r) == "".join(a) for r, a in files.values()) or sorted(removed) == sorted(added)


def szz_introducers(repo: str, fix_sha: str, meta: bool = False) -> set[str]:
    """SZZ: the commits that last touched the code lines a fix deleted or changed (blame of the fix's
    parent). Reads only the fix and its ancestors, so it is safe to answer once the fix is released.
    Shared by the oracle (labels) and the sandbox host (outcomes the system may see at T).
    meta=True (meta-change-aware SZZ): blame follows lines moved or copied between files (-M -C), and a commit
    that only reformatted or moved code is skipped (--ignore-rev), so the blame lands on whoever wrote the logic."""
    if not run_git(repo, "rev-list", "--parents", "-n", "1", fix_sha).split()[1:]:
        return set()   # root commit: no parent to blame
    out, path = set(), None
    for line in run_git(repo, "diff", "-U0", "--no-renames", f"{fix_sha}^", fix_sha).splitlines():
        if line.startswith("--- a/"):
            path = line[6:]
        elif line.startswith("--- "):
            path = None
        elif line.startswith("@@") and path:
            m = re.match(r"@@ -(\d+)(?:,(\d+))? ", line)
            start, n = int(m.group(1)), int(m.group(2) or 1)
            if n == 0 or SZZ_SKIP.search(path):
                continue
            ignore, shas = [], None
            for _ in range(4 if meta else 1):
                try:
                    blame = run_git(repo, "blame", "-w", *(["-M", "-C"] if meta else []),
                                    *[f"--ignore-rev={x}" for x in ignore], "--porcelain",
                                    "-L", f"{start},{start + n - 1}", f"{fix_sha}^", "--", path)
                except GitError:
                    shas = None
                    break   # one hunk git cannot blame must not stop a whole replay; the others still count
                shas = {l.split()[0] for l in blame.splitlines() if re.match(r"^[0-9a-f]{40} \d+ \d+", l)}
                skip = sorted(s for s in shas if s not in ignore and is_meta_change(repo, s)) if meta else []
                if not skip:
                    break
                ignore += skip
            if shas:
                out |= shas
    return out
