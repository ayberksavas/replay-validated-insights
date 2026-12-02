"""TestWriter: the Writer's active check of a suspected bug, by writing a test for it (runs in the sandbox).

For a commit flagged as risky at T, it asks Claude (through the host's gateway; the sandbox has no
network and no key) for one small pytest file that should FAIL on the code as of T if the commit
introduced the bug it suspects, and pass once the bug is fixed. It sees what anyone could see at T:
the commit's diff (from the host, which refuses commits after T), the outline of the files it touched
in the code as of T, and the change record. The host runs the test in a separate container and sends
back errors; a test that does not even run (import error, syntax error) gets one revision with that
error in the prompt. The test only reports a suspicion: it is validated later by the real fix.
"""
from ..insight import compact_diff, clip

TEST_SYSTEM = """You are a careful engineer writing ONE regression test for a suspected bug in a Python project.
You get a recent commit (its subject, changed lines and the outline of the files it touched) and the
suspicion that it introduced a bug. Write a single self-contained pytest file that exercises the changed
behaviour and FAILS if the bug is present, PASSES if the code behaves correctly.
Rules:
- import the project's public modules the way its users do (e.g. `import click`); the project root and
  its `src/` folder are on sys.path; no network, no files outside a temporary directory (use tmp_path);
- only the standard library, pytest and the project itself are installed;
- keep it short (under 60 lines), deterministic and fast (under 10 seconds);
- if you cannot think of a concrete failing scenario, return an empty `code` and say why.
Return JSON only, matching the schema."""

TEST_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["code", "target", "why"],
               "properties": {"code": {"type": "string"}, "target": {"type": "string"}, "why": {"type": "string"}}}


class TestWriter:
    def __init__(self, diff_lines=80, per_file=30, effort="medium"):
        self.diff_lines, self.per_file, self.effort = diff_lines, per_file, effort
        self.stats = {"requests": 0, "tests_written": 0, "revisions": 0, "declined": 0}

    def write(self, view, kb, watcher, sha, feedback=None, previous=None) -> dict:
        """-> {"sha", "code" (may be ""), "target", "why", "revision": bool}"""
        rec = watcher.records.get(sha) if watcher else None
        c = kb.commit(sha)
        if c is None:
            raise ValueError(f"commit {sha[:12]} is not visible in the sandbox")
        diff = view.diff(sha)
        keep = [f["path"] for f in kb.commit_files(sha) if not f["is_test"] and not f["is_doc"]]
        keepset = set(keep)
        text, _cut = compact_diff(diff, lambda p: p in keepset, max_lines=self.diff_lines, per_file=self.per_file)
        outline = []
        code = getattr(view, "code", None)
        for p in keep[:4]:
            if code is not None and code.exists(p):
                outline.append(f"{p}: " + ", ".join(code.outline(p, limit=20)))
        user = [f"COMMIT {sha[:10]} | {clip(c['message'].splitlines()[0], 160)}",
                f"what it changed: {watcher.describe(rec)}" if rec else "",
                "FILES AS OF NOW:\n" + "\n".join(outline) if outline else "",
                "CHANGED LINES:\n" + text]
        if feedback:
            self.stats["revisions"] += 1
            user += ["YOUR PREVIOUS TEST DID NOT RUN. Fix it. Error output:\n" + feedback[-1500:],   # raw: line breaks matter
                     "PREVIOUS TEST:\n" + (previous or "")[:3000]]
        self.stats["requests"] += 1
        resp = view.llm(system=TEST_SYSTEM, user="\n\n".join(u for u in user if u), schema=TEST_SCHEMA,
                        effort=self.effort, max_tokens=3000, tag="writer_test")
        data = _parse(resp)
        if not data or not (data.get("code") or "").strip():
            self.stats["declined"] += 1
            return {"sha": sha, "code": "", "target": "", "why": (data or {}).get("why", resp.get("skipped") or "no answer"),
                    "revision": bool(feedback)}
        self.stats["tests_written"] += 1
        return {"sha": sha, "code": data["code"], "target": clip(data.get("target", ""), 200), "why": clip(data.get("why", ""), 300),
                "revision": bool(feedback)}


def _parse(resp):
    import json
    text = (resp or {}).get("text")
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None
