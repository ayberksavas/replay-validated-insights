"""Facts from the KnowledgeBase index for one change task, as prompt text (runs in the sandbox).

This is what the index knows without the wiki: how often each candidate file changed and was fixed, by how
many people, its latest fixes, and earlier issues with similar words together with the files that resolved them.
"""
from datetime import datetime, timezone

from .links import closes


def _day(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d")


def _subject(kb, sha, n=90):
    return ((kb.commit(sha)["message"] or "").splitlines() or [""])[0][:n]


def own_numbers(kb, number) -> set:
    """The task's own number, the pull requests that say they close it, and the issues it says it closes. Whatever
    the KB holds about these is (part of) the answer, even when it was written before T."""
    out, tag = {number}, f"#{number}"
    me = kb.issues.get(number)
    if me:
        out |= closes(f"{me['title']}\n{me['body']}")
    for n, i in kb.issues.items():
        if tag in i["body"] or tag in i["title"]:
            if number in closes(f"{i['title']}\n{i['body']}"):
                out.add(n)
    return out


def index_facts(kb, text, paths, hide=(), budget=6000, k_issues=5) -> str:
    hide = set(hide)
    skip = lambda sha: bool(kb.commit_refs.get(sha, set()) & hide)
    lines = ["File history so far:"]
    for p in paths:
        s = kb.file_stats(p)
        if not s["commits"]:
            lines.append(f"- {p}: no history")
            continue
        fixes = sorted((f for f in kb.fixes_of(p) if not skip(f)), key=lambda f: (-kb.commit(f)["ts"], f))[:2]
        lines.append(f"- {p}: {s['commits']} commits, {s['fixes']} bug fixes, {s['n_authors']} authors, last changed {_day(s['last_ts'])}"
                     + ("; latest fixes: " + "; ".join(_subject(kb, f) for f in fixes) if fixes else ""))
    similar = []
    for n, _ in kb.search_issues(text, k=k_issues * 4, exclude=hide):
        files = sorted({f["path"] for sha in kb.issue_commits.get(n, ()) if not skip(sha)
                        for f in kb.commit_files(sha) if not f["is_test"] and not f["is_doc"]})
        if files:
            similar.append(f"- #{n} {kb.issues[n]['title'][:110]} -> changed {', '.join(files[:4])}"
                           + (f" and {len(files) - 4} more" if len(files) > 4 else ""))
        if len(similar) >= k_issues:
            break
    if similar:
        lines += ["Earlier issues with similar words, and the files changed for them:"] + similar
    out, used = [], 0
    for l in lines:
        if used + len(l) + 1 > budget:
            break
        out.append(l)
        used += len(l) + 1
    return "\n".join(out)
