"""Audit trail of what a sandboxed system asked for, and a scanner that checks it after the run.

HOST ONLY (never copied into a sandbox: the log must live where the system under test cannot write).
Per sandbox, `<sandbox dir>.audit/` (or `$TM_AUDIT_DIR/<name>/`) holds:
  requests.jsonl  every request the sandbox made to the host (diff / file_at / introducers), the cursor T at
                  that moment, and whether the host allowed it
  llm.jsonl       every LLM request the sandbox sent (full prompt text) with the cursor T
  worker.log      the worker's stderr; the jail writes a `TM_JAIL_DENY` line for every blocked action, even if the
                  predictor swallows the exception. The host brackets its own leak probe with TM_PROBE markers.
  summary.json    written by `scan` when the host closes

`scan` then reads the trail against the full store and reports:
  HIGH  blocked_request   the sandbox asked for a commit that was not released at T
  HIGH  future_commit     a request was allowed for a commit newer than T (host bug)
  HIGH  jail_denied       the sandbox tried to read/write/connect outside its box (excluding the host's own probe)
  HIGH  future_sha        a prompt names a commit that did not exist yet at T
  HIGH  canary            a planted canary string reached a prompt
  WARN  future_issue_ref  a prompt cites issue/PR #N that was opened after T (typical cause: text edited later)
  WARN  future_date       a prompt contains a calendar date after T
"""
import json
import os
import re
import shutil
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone

SHA_RE = re.compile(r"\b[0-9a-f]{7,40}\b")
REF_RE = re.compile(r"(?<![\w/])#(\d{1,6})\b")
DATE_RE = re.compile(r"\b(20\d\d)-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])\b")
DAY = 86400
HIGH = ("blocked_request", "future_commit", "jail_denied", "future_sha", "canary")
WARN = ("future_issue_ref", "future_date")
MAX_EXAMPLES = 5


def audit_dir_for(root: str) -> str:
    base = os.environ.get("TM_AUDIT_DIR")
    return os.path.join(base, os.path.basename(os.path.normpath(root))) if base else os.path.normpath(root) + ".audit"


class AuditLog:
    """Append-only JSONL writers, owned by the host process."""

    def __init__(self, path: str):
        self.dir = os.path.abspath(path)
        os.makedirs(self.dir, exist_ok=True)
        self._req = open(os.path.join(self.dir, "requests.jsonl"), "a", encoding="utf-8")
        self._llm = open(os.path.join(self.dir, "llm.jsonl"), "a", encoding="utf-8")
        self._seq = 0
        self._systems = set()

    def request(self, t, op, verdict, reason=None, **kw):
        self._seq += 1
        self._req.write(json.dumps({"seq": self._seq, "t": t, "op": op, "verdict": verdict, "reason": reason, **kw},
                                   sort_keys=True) + "\n")
        self._req.flush()

    def llm(self, t, request):
        self._seq += 1
        system = request.get("system") or ""
        key = str(hash(system))
        turns = request.get("turns") or []
        # a conversation is sent again with every turn: log only what is new in it, so that nothing is stored twice
        row = {"seq": self._seq, "t": t, "tag": request.get("tag"), "system_id": key,
               "user": turns[-1]["user"] if turns else request.get("user") or "", **({"turn": len(turns)} if turns else {})}
        prefix = request.get("prefix") or ""
        if prefix and (t, hash(prefix)) not in self._systems:
            self._systems.add((t, hash(prefix)))
            row["prefix"] = prefix
        if key not in self._systems:       # the system prompt is static: store it once
            self._systems.add(key)
            row["system"] = system
        self._llm.write(json.dumps(row, sort_keys=True) + "\n")
        self._llm.flush()

    def close(self):
        for f in (self._req, self._llm):
            try:
                f.close()
            except OSError:
                pass


def whole_prompt(request) -> str:
    """Everything the model would read, for the leak check: a conversation counts with all its turns."""
    turns = request.get("turns") or []
    return "\n".join([request.get("system") or "", request.get("prefix") or "", request.get("user") or "", *(t["user"] for t in turns)])


def _jsonl(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


def _jail_denials(path):
    """TM_JAIL_DENY lines of worker.log outside the host's probe brackets."""
    out, probing = [], False
    if not os.path.exists(path):
        return out
    with open(path, "rb") as f:
        for raw in f:
            line = raw.decode("utf-8", "replace").rstrip("\n")
            if line.startswith("TM_PROBE_BEGIN"):
                probing = True
            elif line.startswith("TM_PROBE_END"):
                probing = False
            elif line.startswith("TM_JAIL_DENY") and not probing:
                parts = line.split("\t", 2)
                out.append({"event": parts[1] if len(parts) > 1 else "?", "args": parts[2] if len(parts) > 2 else ""})
    return out


def _ctx(text, m, width=60):
    a, b = max(0, m.start() - width), min(len(text), m.end() + width)
    return text[a:b].replace("\n", " ")


def scan(audit_dir: str, db_path: str, canaries=()) -> dict:
    """Check one audit directory against the full store. Returns {"high": n, "warn": n, "findings": {...}, ...}."""
    db = sqlite3.connect(f"file:{os.path.abspath(db_path)}?mode=ro", uri=True)
    commit_ts = {r[0]: r[1] for r in db.execute("SELECT sha, ts FROM commits")}
    by7 = defaultdict(list)
    for sha, ts in commit_ts.items():
        by7[sha[:7]].append((sha, ts))
    issue_ts = {r[0]: r[1] for r in db.execute("SELECT number, ts FROM issues")}
    db.close()

    found = defaultdict(list)
    counts = Counter()

    def add(kind, example):
        counts[kind] += 1
        if len(found[kind]) < MAX_EXAMPLES:
            found[kind].append(example)

    requests = _jsonl(os.path.join(audit_dir, "requests.jsonl"))
    probing = False
    for r in requests:
        if r["op"] in ("probe_begin", "probe_end"):   # the host's own leak probe asks for the future on purpose
            probing = r["op"] == "probe_begin"
            continue
        if probing:
            continue
        if r["verdict"] == "blocked":
            add("blocked_request", {k: r.get(k) for k in ("seq", "t", "op", "sha", "reason")})
        elif r.get("sha") in commit_ts and commit_ts[r["sha"]] > r["t"]:
            add("future_commit", {k: r.get(k) for k in ("seq", "t", "op", "sha")} | {"commit_ts": commit_ts[r["sha"]]})
    for d in _jail_denials(os.path.join(audit_dir, "worker.log")):
        add("jail_denied", d)

    prompts = _jsonl(os.path.join(audit_dir, "llm.jsonl"))
    for r in prompts:
        t = r["t"]
        if t is None:
            continue
        for label, text in (("user", r["user"]), ("system", r.get("system") or ""), ("prefix", r.get("prefix") or "")):
            if not text:
                continue
            where = {"seq": r["seq"], "t": t, "tag": r["tag"], "in": label}
            for m in SHA_RE.finditer(text):
                for sha, ts in by7.get(m.group()[:7], ()):
                    if sha.startswith(m.group()) and ts > t:
                        add("future_sha", {**where, "sha": sha[:12], "commit_ts": ts, "context": _ctx(text, m)})
            for m in REF_RE.finditer(text):
                n = int(m.group(1))
                if n in issue_ts and issue_ts[n] > t + 1:     # +1 s: an Output-3 query issue is opened right after T
                    add("future_issue_ref", {**where, "ref": f"#{n}", "opened": issue_ts[n], "context": _ctx(text, m)})
            horizon = datetime.fromtimestamp(t + DAY, timezone.utc).strftime("%Y-%m-%d")
            for m in DATE_RE.finditer(text):
                if m.group() > horizon:
                    add("future_date", {**where, "date": m.group(), "context": _ctx(text, m)})
            for c in canaries:
                for m in re.finditer(re.escape(c) + r"(?:@(\d+))?", text):
                    if m.group(1) is None or int(m.group(1)) > t:     # no stamp: always a leak; stamped: only if not yet visible
                        add("canary", {**where, "canary": m.group(), "context": _ctx(text, m)})
    out = {"dir": os.path.abspath(audit_dir), "requests": len(requests), "prompts": len(prompts),
           "high": sum(counts[k] for k in HIGH), "warn": sum(counts[k] for k in WARN),
           "counts": dict(counts), "findings": dict(found)}
    with open(os.path.join(audit_dir, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, indent=1)
    return out


def render(res: dict) -> str:
    lines = [f"audit {res['dir']}",
             f"  {res['requests']} host requests, {res['prompts']} LLM prompts  ->  {res['high']} HIGH, {res['warn']} warnings"]
    for kind in HIGH + WARN:
        if res["counts"].get(kind):
            lines.append(f"  [{'HIGH' if kind in HIGH else 'warn'}] {kind}: {res['counts'][kind]}")
            for ex in res["findings"][kind]:
                lines.append("      " + json.dumps(ex, ensure_ascii=False)[:300])
    if not res["counts"]:
        lines.append("  nothing suspicious found")
    return "\n".join(lines)


def plant_canary(src_db: str, dst_db: str, token: str, last_n=50) -> int:
    """Copy the store and write `token` into the text of the newest commits, issues and comments. Run the system on
    the copy: the token must never show up in a prompt for a step before the row's visibility time."""
    shutil.copyfile(src_db, dst_db)
    db = sqlite3.connect(dst_db)
    n = 0
    # each row gets `token@<its visibility time>`, so a hit is only a leak when the prompt's T is earlier than that
    for sql in ("UPDATE commits SET message = message || ' ' || ? || '@' || ts WHERE sha IN (SELECT sha FROM commits ORDER BY ts DESC LIMIT ?)",
                "UPDATE issues SET body = IFNULL(body,'') || ' ' || ? || '@' || ts WHERE number IN (SELECT number FROM issues ORDER BY ts DESC LIMIT ?)",
                "UPDATE comments SET body = IFNULL(body,'') || ' ' || ? || '@' || ts WHERE id IN (SELECT id FROM comments ORDER BY ts DESC LIMIT ?)"):
        n += db.execute(sql, (token, last_n)).rowcount
    db.commit()
    db.close()
    return n


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="tm audit", description="scan audit trails written by sandbox runs")
    ap.add_argument("dirs", nargs="+", help="audit directories (<sandbox dir>.audit, or $TM_AUDIT_DIR/<name>)")
    ap.add_argument("--db", required=True, help="the repo's tm.db (the store the replay used)")
    ap.add_argument("--canary", action="append", default=[], help="a planted canary string to look for (repeatable)")
    a = ap.parse_args(argv)
    bad = 0
    for d in a.dirs:
        res = scan(d, a.db, a.canary)
        print(render(res))
        bad += res["high"]
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
