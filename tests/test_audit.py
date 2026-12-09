"""The audit trail: what the sandbox asked for is logged by the host, outside the sandbox dir, and the scanner
flags anything that looks like reading the future."""
import os
import sqlite3
import subprocess

from conftest import ts
from timemachine.audit import scan, plant_canary, AuditLog
from timemachine.sandbox.host import SandboxHost

T = ts("2020-04-01T00:00:00Z")


def _future_sha(repo):
    return subprocess.run(["git", "-C", repo, "log", "-1", "--format=%H"], capture_output=True, text=True).stdout.strip()


def test_clean_run_has_no_findings_and_log_is_outside_sandbox(world):
    db, repo = world
    with SandboxHost(db, repo, "kb_heuristic") as h:
        h.advance(T)
        audit_dir, root = h.audit_dir, h.root
        h.probe()                       # the host's own leak probe must not count as a finding
    assert not audit_dir.startswith(root + os.sep) and os.path.isfile(os.path.join(audit_dir, "requests.jsonl"))
    assert h.audit_summary["high"] == 0, h.audit_summary
    assert not os.path.exists(os.path.join(root, "worker.log"))   # nothing the sandbox could tamper with


def test_future_diff_request_is_logged_as_blocked(world):
    db, repo = world
    with SandboxHost(db, repo, "kb_heuristic") as h:
        h.advance(T)
        r = h._serve({"rpc": "diff", "sha": _future_sha(repo)})
        assert "LeakageError" in r["error"]
    s = h.audit_summary
    assert s["counts"]["blocked_request"] == 1 and s["high"] == 1, s


def test_jail_denials_are_logged_even_outside_the_probe(world):
    db, repo = world
    with SandboxHost(db, repo, "kb_heuristic") as h:
        h.advance(T)
        h._probe(None)                  # same actions as the probe, but not bracketed: counts as real
    s = h.audit_summary
    assert s["counts"]["jail_denied"] >= 4, s
    events = {f["event"] for f in s["findings"]["jail_denied"]}
    assert events & {"open", "sqlite3.connect", "os.listdir", "socket.connect", "socket.getaddrinfo", "subprocess.Popen"}, events


def test_prompt_scan_flags_future_sha_issue_date_and_canary(world):
    db, repo = world
    fut = _future_sha(repo)
    with SandboxHost(db, repo, "kb_heuristic") as h:
        h.advance(T)
        prompt = f"look at {fut[:10]} and issue #9 (see #1) due 2020-12-25, also past 2020-02-10 CANARY-XYZ@{ts('2020-12-01T00:00:00Z')} and CANARY-XYZ@{ts('2020-01-01T00:00:00Z')}"
        h._serve({"rpc": "llm", "request": {"system": "sys", "user": prompt, "tag": "t"}})
        d = h.audit_dir
    res = scan(d, db, canaries=["CANARY-XYZ"])
    c = res["counts"]
    assert c["future_sha"] == 1 and c["future_issue_ref"] == 1 and c["future_date"] == 1, res
    assert c["canary"] == 1, res                                       # the stamp in the past is visible at T: not a leak
    assert res["findings"]["future_issue_ref"][0]["ref"] == "#9"       # #1 is in the past: not flagged
    assert res["high"] == 2 and res["warn"] == 2


def test_clean_prompt_is_not_flagged(world):
    db, repo = world
    with SandboxHost(db, repo, "kb_heuristic") as h:
        h.advance(T)
        h._serve({"rpc": "llm", "request": {"system": "s", "user": "issue #1 on 2020-02-10, abcdef1234567 is not a commit"}})
    assert h.audit_summary["counts"] == {}, h.audit_summary


def test_plant_canary_marks_the_newest_rows(world, tmp_path):
    db, _ = world
    dst = str(tmp_path / "canary.db")
    assert plant_canary(db, dst, "ZZ-CANARY-ZZ", last_n=2) > 0
    c = sqlite3.connect(dst)
    assert c.execute("SELECT COUNT(*) FROM commits WHERE message LIKE '%ZZ-CANARY-ZZ%'").fetchone()[0] == 2
    assert c.execute("SELECT COUNT(*) FROM issues WHERE body LIKE '%ZZ-CANARY-ZZ%'").fetchone()[0] == 2
