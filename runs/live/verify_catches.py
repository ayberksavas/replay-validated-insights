"""Check every bug counted as "caught" in a live run, with git directly (not the evaluator's code).

For each step's flagged commits that the run counted as bugs:
- the commit was visible at T (committer date <= T) and the flag was made at T,
- a later commit (date > T, within the window) is a fix whose diff changes lines that `git blame` on the
  fix's parent attributes to the flagged commit.
Prints one evidence line per caught bug and how many passed.

    .venv/Scripts/python runs/live/verify_catches.py opus
"""
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.join(HERE, "..", "..", "data", "gabrieldemarmiesse__python-on-whales", "repo")
FIX = re.compile(r"\b(fix(e[sd])?|bug(fix)?|hotfix|regression|resolve[sd]?|patch)\b", re.I)


def git(*a):
    return subprocess.run(["git", "-C", REPO, *a], capture_output=True, text=True, encoding="utf-8", errors="replace").stdout


def day(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d")


def blamed_by(fix):
    """Commits that last wrote the lines this fix removes or changes (blame on the fix's parent)."""
    out, path = set(), None
    for line in git("diff", "-U0", "--no-renames", f"{fix}^", fix).splitlines():
        if line.startswith("--- a/"):
            path = line[6:]
        elif line.startswith("--- "):
            path = None
        elif line.startswith("@@") and path and not re.search(r"(^|/)tests?/|test_|\.md$|\.rst$", path):
            m = re.match(r"@@ -(\d+)(?:,(\d+))?", line)
            start, n = int(m.group(1)), int(m.group(2) or 1)
            if n:
                for l in git("blame", "-w", "--line-porcelain", "-L", f"{start},{start + n - 1}", f"{fix}^", "--", path).splitlines():
                    if re.match(r"^[0-9a-f]{40} ", l):
                        out.add(l[:40])
    return out


def steps_of(tag):
    """The run's per-step flags, rebuilt from the response cache (audit_leakage.py shows the replay is exact)."""
    sys.path.insert(0, HERE)
    sys.path.insert(0, os.path.join(HERE, "..", ".."))
    from audit_leakage import RUNS, D, TIMES
    from timemachine.evaluate import replay_incremental
    from timemachine.llm import LLMGateway
    import tempfile
    _, model, preds, opts, notebook = next(r for r in RUNS if r[0] == tag)
    llm = LLMGateway(model=model, cache_path=os.path.join(D, "llm_cache.jsonl"), mode="dry-run")
    mem = {"memory_paths": {"claude_insight": os.path.join(tempfile.mkdtemp(), "nb.jsonl")}} if notebook else {}
    res = replay_incremental(os.path.join(D, "tm.db"), os.path.join(D, "repo"), preds, TIMES, llm=llm,
                             options={"claude_insight": opts} if opts else None, **mem)
    return res["steps"]


def main(tag, window_days=180):
    later = [l.split("") for l in git("log", "--all", "--no-merges", "--format=%H%ct%s").splitlines()]
    ok = bad = 0
    seen = set()
    for st in steps_of(tag):
        T = st["T"]
        for f in (st.get("by_predictor") or {}).get("claude_insight", {}).get("risky", []):
            if not f.get("bug_fixed_at") or (T, f["sha"]) in seen:
                continue
            seen.add((T, f["sha"]))
            sha = f["sha"]
            ct = int(git("show", "-s", "--format=%ct", sha).strip())
            fixes = [(h, int(t), s) for h, t, s in later if T < int(t) <= T + window_days * 86400 and FIX.search(s)]
            hit = next(((h, t, s) for h, t, s in sorted(fixes, key=lambda x: x[1]) if sha in blamed_by(h)), None)
            good = ct <= T and hit is not None
            ok += good
            bad += not good
            subj = git("show", "-s", "--format=%s", sha).strip()
            print(f"{'OK ' if good else 'BAD'} flagged {day(T)}: {sha[:8]} (committed {day(ct)}) {subj[:55]!r}"
                  + (f"\n      fixed {day(hit[1])} by {hit[0][:8]} {hit[2][:60]!r}" if hit else "\n      no blaming fix found"))
    print(f"\n{tag}: {ok} caught bugs confirmed with git, {bad} not confirmed")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "opus")
