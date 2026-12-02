"""Host side of the Writer's test-based check: run the tests it writes in a locked-down container.

The Writer (in the sandbox) suspects a bug in a flagged commit and writes a pytest file for it
(system/testwriter.py). The host runs that file against the project's code in a fresh container with
no network, a read-only root filesystem, no capabilities, an unprivileged user and memory / process
limits; the code tree is mounted read-only and copied into a RAM-backed work dir. Three runs:
- at the flagged commit's parent: the behaviour before the commit,
- at T (the code the Writer could see): does the test reproduce the suspected bug?
- at the real fix (host only, after the fact): does the test pass once the bug is fixed?
A test that errors at T (does not even run) goes back to the Writer once, with the error output.
Outcomes per test: reproduced at T, introduced by the commit (passes at the parent, fails at T),
confirmed (fails at T, passes at the fix), passes at T, broken.
Limits: the image has Python 3.12 and pytest only, so projects with third-party runtime dependencies
need an image that has them (--verify-image).
"""
import io
import os
import re
import shutil
import subprocess
import tarfile
import tempfile

from .gitutil import run_git
from .groundtruth import DAY
from .snapshot import commit_at

VERIFY_IMAGE = "tm-verify:py312"
DOCKERFILE = "FROM python:3.12-slim\nRUN pip install --no-cache-dir pytest==8.3.5\n"
SUMMARY_RE = re.compile(r"(\d+) (passed|failed|error|errors)\b")


def docker_ok() -> bool:
    try:
        return subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def ensure_verify_image(image=VERIFY_IMAGE):
    """Build the test image once (this build is the only step with network access)."""
    if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode == 0:
        return
    subprocess.run(["docker", "build", "-q", "-t", image, "-"], input=DOCKERFILE.encode(), check=True, capture_output=True)


def export_tree(repo, sha, dest):
    data = subprocess.run(["git", "-C", repo, "archive", "--format=tar", sha], check=True, capture_output=True).stdout
    with tarfile.open(fileobj=io.BytesIO(data)) as t:
        t.extractall(dest, filter="data")


class TestRunner:
    def __init__(self, repo, image=VERIFY_IMAGE, timeout=120):
        self.repo, self.image, self.timeout = repo, image, timeout
        self.runs = 0

    def run(self, sha, code, name="test_writer_check.py") -> dict:
        """Run one pytest file against the tree of `sha`. -> {"status": pass|fail|error, "output"}"""
        work = tempfile.mkdtemp(prefix="tm_verify_")
        try:
            tree, tests = os.path.join(work, "tree"), os.path.join(work, "tests")
            os.makedirs(tree); os.makedirs(tests)
            export_tree(self.repo, sha, tree)
            with open(os.path.join(tests, name), "w", encoding="utf-8") as f:
                f.write(code)
            script = ("cp -r /src /tmp/w && cp -r /tests /tmp/w/tm_writer_tests && cd /tmp/w && "
                      f"PYTHONPATH=/tmp/w/src:/tmp/w timeout {self.timeout} python -m pytest -q -p no:cacheprovider "
                      "tm_writer_tests > /tmp/out 2>&1; code=$?; tail -n 60 /tmp/out; echo TM_EXIT=$code")
            cmd = ["docker", "run", "--rm", "--network", "none", "--read-only", "--tmpfs", "/tmp:rw,exec,size=512m",
                   "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", "65534:65534",
                   "--pids-limit", "256", "--memory", "1g", "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "HOME=/tmp",
                   "-v", f"{tree}:/src:ro", "-v", f"{tests}:/tests:ro", self.image, "sh", "-c", script]
            p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=self.timeout + 120)
            self.runs += 1
            out = p.stdout + p.stderr
            m = re.search(r"TM_EXIT=(\d+)", out)
            code_ = int(m.group(1)) if m else -1
            counts = {k.rstrip("s"): int(n) for n, k in SUMMARY_RE.findall(out)}
            if code_ == 0:
                status = "pass"
            elif code_ == 1 and counts.get("failed") and not counts.get("error"):
                status = "fail"
            else:
                status = "error"
            return {"status": status, "exit": code_, "output": out.replace("TM_EXIT", "exit")[-3000:]}
        finally:
            shutil.rmtree(work, ignore_errors=True)


def fix_of(oracle, sha, T, window_days):
    """The earliest bug fix in (T, T+window] that SZZ traces back to `sha` (None if none)."""
    for fx in sorted(oracle.fix_commits(T, T + window_days * DAY), key=lambda r: r["ts"]):
        if sha in oracle.introducers(fx["sha"]):
            return fx
    return None


def verify_commits(host, runner, oracle, repo, T, shas, window_days, retry=True) -> list[dict]:
    """Ask the sandbox's Writer for a test per flagged commit and run it (see the module docstring)."""
    out = []
    code_at_T = commit_at(repo, T)
    for sha in shas:
        t = host.write_test(sha)
        row = {"T": T, "sha": sha, "target": t.get("target"), "why": t.get("why"), "revised": False}
        if not t.get("code"):
            row["outcome"] = "declined"
            out.append(row)
            continue
        r_T = runner.run(code_at_T, t["code"])
        if r_T["status"] == "error" and retry:
            t2 = host.write_test(sha, feedback=r_T["output"], previous=t["code"])
            if t2.get("code"):
                t, row["revised"] = t2, True
                r_T = runner.run(code_at_T, t["code"])
        row["code"], row["at_T"], row["output_at_T"] = t["code"], r_T["status"], r_T["output"][-800:]
        if r_T["status"] == "error":
            row["outcome"] = "broken"
            out.append(row)
            continue
        parents = run_git(repo, "rev-list", "--parents", "-n", "1", sha).split()[1:]
        row["at_parent"] = runner.run(parents[0], t["code"])["status"] if parents else None
        fx = fix_of(oracle, sha, T, window_days)
        row["fix"] = fx["sha"] if fx else None
        row["at_fix"] = runner.run(fx["sha"], t["code"])["status"] if fx else None
        row["outcome"] = ("confirmed" if r_T["status"] == "fail" and row["at_fix"] == "pass" else
                          "introduced" if r_T["status"] == "fail" and row["at_parent"] == "pass" else
                          "reproduced" if r_T["status"] == "fail" else "passes at T")
        out.append(row)
    return out


def summarize(rows) -> dict:
    from collections import Counter
    c = Counter(r["outcome"] for r in rows)
    return {"flagged": len(rows), "tests_written": len(rows) - c["declined"], "revised": sum(r["revised"] for r in rows),
            "outcomes": dict(c), "with_real_fix": sum(1 for r in rows if r.get("fix")),
            "reproduced_at_T": sum(1 for r in rows if r.get("at_T") == "fail")}
