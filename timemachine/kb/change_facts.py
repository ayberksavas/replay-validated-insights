"""What one commit looks like, as numbers, from its diff and message only (runs in the sandbox and in training).

No history: how the new code reads (branches, returns, exceptions), how the change is spread,
and what comes with it (tests, docs, a long explanation). kb_bugs ranks each fact among the step's candidates."""
import math
import re
from collections import Counter

from .code import DOC_RE, TEST_RE

BRANCH_RE = re.compile(r"^\s*(if|elif|else|for|while|except|try|with|case)\b|\b(and|or|not)\b")
DEF_RE = re.compile(r"^(async\s+)?def\s+\w+\s*\(")
SUBJECT = {k: re.compile(v, re.I) for k, v in {
    "says_added": r"\badded\b|\badd\b|\ballowed\b|\bsupport",
    "says_refactor": r"\brefactor|\bsimplif|\bmoved?\b|\breplaced?\b|\brenamed?\b|\bused?\b|\bmade\b|\bavoid|\bunif",
    "says_cleanup": r"\bcleanup|\bremoved\b|\bunused|\bisort|\bstyle|\btypo|\bflake8|\bblack\b|\bimports?\b|\bdocstring|\bcomment",
    "says_faster": r"\boptimi|\breduc|\bperform|\bcach|\bspeed",
    "says_fixed": r"\bfixed\b.*\bfixed\b|\bcorrected|\bprevented|\bcrash|\bregression",
    "says_version": r"\bdeprecat|\bversion|\bbump|\badvanced"}.items()}


def change_facts(message, diff):
    """{fact: number}. Works on any unified diff; context lines are skipped, a hunk is a run of changed lines."""
    files, kind, header, running = {}, None, True, False
    path, side = None, Counter()
    for line in (diff or "").split("\n"):
        if line.startswith("diff --git "):
            m = re.match(r"diff --git a/(.+?) b/(.+)$", line)
            path, header, running = (m.group(2) if m else None), True, False
            kind = None if not path else "test" if TEST_RE.search(path) else "doc" if DOC_RE.search(path) else "code"
            if kind == "code":
                files[path] = {"+": [], "-": [], "hunks": 0, "new": False}
        elif kind is None:
            continue
        elif line.startswith("@@"):
            header, running = False, False
        elif header:
            if kind == "code" and line.startswith("new file"):
                files[path]["new"] = True
        elif line[:1] in ("+", "-"):
            if kind != "code":
                side[kind + line[0]] += 1
                continue
            files[path]["hunks"] += not running
            running = True
            text = line[1:].strip()
            if text and text[0] != "#":
                files[path][line[0]].append(text)
        else:
            running = False
    add, old = [x for f in files.values() for x in f["+"]], [x for f in files.values() for x in f["-"]]
    n = max(1, len(add) + len(old))
    share = [(len(f["+"]) + len(f["-"])) / n for f in files.values()]
    branches = sum(bool(BRANCH_RE.search(x)) for x in add)
    subject = (message or "").split("\n")[0]
    return {
        "added": len(add), "deleted": len(old), "code_files": len(files), "hunks": sum(f["hunks"] for f in files.values()),
        "spread": round(-sum(q * math.log(q) for q in share if q), 9), "moved": 2 * sum((Counter(add) & Counter(old)).values()) / n,
        "rewritten": len(old) / n, "branches": branches, "branches_removed": sum(bool(BRANCH_RE.search(x)) for x in old),
        "branch_share": branches / n, "defs_removed": sum(bool(DEF_RE.match(x)) for x in old),
        "defs_added": sum(bool(DEF_RE.match(x)) for x in add), "new_file": float(any(f["new"] for f in files.values())),
        "returns": sum("return" in x for x in add), "exceptions": sum("raise" in x or "except" in x for x in add),
        "nones": sum("None" in x for x in add), "import_share": sum(x.startswith(("import ", "from ")) for x in add + old) / n,
        "string_share": sum(x[0] in "'\"" for x in add + old) / n, "test_lines": side["test+"], "no_tests": float(not (side["test+"] or side["test-"])),
        "doc_lines": side["doc+"], "message_length": len((message or "").strip()),
        **{k: float(bool(r.search(subject))) for k, r in SUBJECT.items()}}
