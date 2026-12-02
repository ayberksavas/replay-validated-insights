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


def szz_introducers(repo: str, fix_sha: str) -> set[str]:
    """SZZ: the commits that last touched the code lines a fix deleted or changed (blame of the fix's
    parent). Reads only the fix and its ancestors, so it is safe to answer once the fix is released.
    Shared by the oracle (labels) and the sandbox host (outcomes the system may see at T)."""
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
            try:
                blame = run_git(repo, "blame", "-w", "--porcelain", "-L", f"{start},{start + n - 1}", f"{fix_sha}^", "--", path)
            except GitError:
                continue   # one hunk git cannot blame must not stop a whole replay; the others still count
            out |= {l.split()[0] for l in blame.splitlines() if re.match(r"^[0-9a-f]{40} \d+ \d+", l)}
    return out
