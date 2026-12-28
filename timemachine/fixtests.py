"""Score patches by behaviour: run the tests that came with the real fix (host only, needs Docker, no LLM).

Line overlap with the real commit (nextchange.score) punishes a correct fix that is written differently. Here a patch
counts as a fix when the real fix's own tests pass on it. For each task:
- before  the code at T with the real fix's test files: at least one test must fail,
- after   the real fix itself: that test must pass.
`must_fix` = tests that pass after but not before; `must_keep` = tests that pass in both. Tests that pass or fail at
random are removed by repeating both sides (see confirm), the real fix then being applied the way a model's patch is,
so the real fix is always judged as solving its own task. A task without
must_fix tests cannot be judged this way (its tests need a Docker engine, a network, an old library, or test nothing
that failed) and is left out for every arm. A patch solves the task when every must_fix and must_keep test passes.

Patches are written by a model, so everything runs in a container like the one of verify.py: no network, read-only
root, no capabilities, unprivileged user, memory / process / time limits. The network is used only to build images.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

from .gitutil import run_git
from .nextchange import safe_start
from .store import connect
from .verify import docker_ok, export_tree

COMMON = "requests tqdm pytest-mock pytz pytest-timeout"
# Newest first; a task uses the first one in which its tests tell before from after.
ENVS = {
    "py312": ("python:3.12-slim", f"pytest==8.3.5 pydantic==2.10.6 typer==0.15.1 {COMMON}"),
    "py39": ("python:3.9-slim", f"pytest==7.4.4 pydantic==1.10.21 typer==0.9.4 {COMMON}"),
    "py37": ("python:3.7-slim", f"pytest==6.2.5 pydantic==1.8.2 typer==0.4.2 {COMMON}"),
}
# The docker command with compose and buildx, but no engine and no socket: python-on-whales downloads it otherwise, and
# commands such as `docker compose config` work without an engine.
DOCKER_CLI = "docker:27-cli"
MARK = "TM_JUNIT_XML"


def image_of(env):
    return f"tm-fixtests:{env}-v2"


def ensure_images(envs=ENVS):
    if not docker_ok():
        raise RuntimeError("Docker is not running: start Docker Desktop and retry")
    for env in envs:
        if subprocess.run(["docker", "image", "inspect", image_of(env)], capture_output=True).returncode:
            base, packages = ENVS[env]
            dockerfile = (f"FROM {base}\nRUN pip install --no-cache-dir {packages}\n"
                          f"COPY --from={DOCKER_CLI} /usr/local/bin/docker /usr/local/bin/docker\n"
                          f"COPY --from={DOCKER_CLI} /usr/local/libexec/docker/cli-plugins /usr/local/libexec/docker/cli-plugins\n")
            p = subprocess.run(["docker", "build", "-q", "-t", image_of(env), "-"], input=dockerfile.encode(), capture_output=True)
            if p.returncode:
                raise RuntimeError(f"building {image_of(env)} failed: {p.stderr.decode(errors='replace')[-600:]}")


def parse_junit(xml: str) -> dict:
    """{test id: passed | failed | skipped}. A test reported twice (body and teardown) passes only if both did."""
    out = {}
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return out
    for c in root.iter("testcase"):
        tid = f"{c.get('classname')}::{c.get('name')}"
        tags = {x.tag for x in c}
        status = "failed" if tags & {"failure", "error"} else "skipped" if "skipped" in tags else "passed"
        out[tid] = status if out.get(tid, "passed") == "passed" else out[tid]
    return out


def solved(results: dict, must_fix, must_keep) -> bool:
    return bool(must_fix) and all(results.get(t) == "passed" for t in [*must_fix, *must_keep])


class FixTests:
    def __init__(self, db_path, repo, timeout=240):
        self.db_path, self.repo, self.timeout = db_path, repo, timeout

    def test_files(self, sha):
        db = connect(self.db_path)
        try:
            return sorted(r[0] for r in db.execute("SELECT DISTINCT path FROM commit_files WHERE sha=? AND is_test=1", (sha,)))
        finally:
            db.close()

    def run(self, env, base, fix, patch=None) -> dict:
        """Tests of `fix` on the tree of `base`, with an optional patch. -> {"results", "exit", "tail"} or {"error"}"""
        work = tempfile.mkdtemp(prefix="tm_fixtests_")
        try:
            tree = os.path.join(work, "tree")
            os.makedirs(tree)
            export_tree(self.repo, base, tree)
            if patch:
                err = self._apply(tree, patch.encode())
                if err:             # the sandbox reads Windows line endings as plain ones, so its patches have none
                    for path in set(re.findall(r"^--- a/(.+)$", patch, re.M)):
                        full = os.path.realpath(os.path.join(tree, path))
                        if full.startswith(os.path.realpath(tree) + os.sep) and os.path.isfile(full):
                            with open(full, "rb") as f:
                                data = f.read()
                            with open(full, "wb") as f:
                                f.write(data.replace(b"\r\n", b"\n"))
                    err = self._apply(tree, patch.replace("\r\n", "\n").encode())
                if err:
                    return {"error": f"the patch does not apply: {err[-300:]}"}
            if base != fix:              # after the patch, so that a patch can never change the tests that judge it
                self._put_tests(fix, tree)
            script = (f"cp -r /src /tmp/w && cd /tmp/w && PYTHONPATH=/tmp/w/src:/tmp/w timeout {self.timeout} python -m pytest -q "
                      "-p no:cacheprovider --continue-on-collection-errors --timeout=20 --junitxml=/tmp/r.xml tests > /tmp/out 2>&1; code=$?; "
                      f"tail -c 1500 /tmp/out; echo; echo TM_EXIT=$code; echo {MARK}; cat /tmp/r.xml 2>/dev/null")
            cmd = ["docker", "run", "--rm", "--network", "none", "--read-only", "--tmpfs", "/tmp:rw,exec,size=768m",
                   "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", "65534:65534", "--pids-limit", "256",
                   "--memory", "1500m", "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "HOME=/tmp", "-e", "LC_ALL=C.UTF-8",
                   "-v", f"{tree}:/src:ro", image_of(env), "sh", "-c", script]
            try:
                p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=self.timeout + 60)
            except subprocess.TimeoutExpired:
                return {"error": "timeout"}
            head, _, xml = p.stdout.partition(MARK + "\n")
            m = re.search(r"TM_EXIT=(\d+)", head)
            if not m:
                return {"error": f"the container failed: {p.stderr[-300:]}"}
            return {"results": parse_junit(xml), "exit": int(m.group(1)), "tail": head[-1500:]}
        finally:
            shutil.rmtree(work, ignore_errors=True)

    @staticmethod
    def _apply(tree, patch: bytes) -> str:
        """'' when the patch was applied (all of it or nothing), else git's message."""
        p = subprocess.run(["git", "apply", "--unidiff-zero", "--whitespace=nowarn", "-"], cwd=tree, input=patch, capture_output=True,
                           env={**os.environ, "GIT_CEILING_DIRECTORIES": os.path.dirname(tree)})
        return "" if p.returncode == 0 else p.stderr.decode(errors="replace") or "git apply failed"

    def _put_tests(self, fix, tree):
        there = set(run_git(self.repo, "ls-tree", "-r", "--name-only", fix).splitlines())
        for path in self.test_files(fix):
            dst = os.path.join(tree, *path.split("/"))
            if path not in there:
                if os.path.exists(dst):
                    os.remove(dst)
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            data = subprocess.run(["git", "-C", self.repo, "show", f"{fix}:{path}"], check=True, capture_output=True).stdout
            with open(dst, "wb") as f:
                f.write(data)

    def check(self, task) -> dict:
        """Can the real fix's tests judge this task? task: {"sha", "ts"}"""
        out = {"sha": task["sha"], "base": None, "env": None, "must_fix": [], "must_keep": [], "tried": {}}
        if not self.test_files(task["sha"]):
            return {**out, "why": "the real fix changed no tests"}
        base = out["base"] = safe_start(self.repo, {"sha": task["sha"], "T": task["ts"] - 1})
        if base is None:
            return {**out, "why": "no safe starting point"}
        for env in ENVS:
            before, after = self.run(env, base, task["sha"]), self.run(env, task["sha"], task["sha"])
            b, a = before.get("results", {}), after.get("results", {})
            fixed = [t for t, s in a.items() if s == "passed" and b.get(t) != "passed"]
            out["tried"][env] = {"passed_after": sum(s == "passed" for s in a.values()), "failed_after": sum(s == "failed" for s in a.values()),
                                 "fixed": len(fixed), "tail": (after.get("tail") or after.get("error") or "")[-400:]}
            if not fixed:
                continue
            keep = [t for t, s in a.items() if s == "passed" and b.get(t) == "passed"]
            c = self.confirm({**out, "env": env, "must_fix": sorted(fixed), "must_keep": sorted(keep), "why": ""})
            if c["env"]:
                return c
        ran = max((v["passed_after"] for v in out["tried"].values()), default=0)
        return {**out, "why": "no test fails before the real fix and passes after it here" if ran else "the tests do not run here"}

    def real_patch(self, base, sha) -> str:
        """Everything the real fix changed outside the tests, as a patch on the starting point."""
        tests = set(self.test_files(sha))
        diff = lambda *a: subprocess.run(["git", "-C", self.repo, "diff", "--no-color", "--no-ext-diff", "--no-renames", *a], check=True, capture_output=True).stdout.decode("utf-8", "replace")
        files = [f for f in diff("-z", "--name-only", base, sha).split("\0") if f and f not in tests]
        return diff("--binary", "-U0", base, sha, "--", *files) if files else ""

    def confirm(self, c, before=2, after=4) -> dict:
        """Repeats both sides and keeps the tests that always gave the same answer."""
        real, fix, keep = self.real_patch(c["base"], c["sha"]), set(c["must_fix"]), set(c["must_keep"])
        if not real:
            return {**c, "env": None, "must_fix": [], "must_keep": [], "confirmed": True, "why": "the real fix changed only tests"}
        for patch, times in ((None, before), (real, after)):
            for _ in range(times):
                res = self.run(c["env"], c["base"], c["sha"], patch).get("results", {})
                passed = {t for t, s in res.items() if s == "passed"}
                fix = fix & passed if patch else fix - passed
                keep &= passed
        dropped = len(c["must_fix"]) + len(c["must_keep"]) - len(fix) - len(keep)
        c = {**c, "must_fix": sorted(fix), "must_keep": sorted(keep), "unstable_dropped": dropped, "confirmed": True}
        return c if fix else {**c, "env": None, "why": "no test fails before the real fix and passes after it every time"}

    def judge(self, check, patch) -> dict:
        if not patch:
            return {"solved": False, "why": "no patch"}
        res = {}
        for _ in range(2):          # a failure must happen twice, so a rare random one is not blamed on the patch
            r = self.run(check["env"], check["base"], check["sha"], patch)
            if "error" in r:
                return {"solved": False, "why": r["error"]}
            res = {**r["results"], **{t: s for t, s in res.items() if s == "passed"}}
            if solved(res, check["must_fix"], check["must_keep"]):
                break
        return {"solved": solved(res, check["must_fix"], check["must_keep"]), "why": "",
                "fixed": sum(res.get(t) == "passed" for t in check["must_fix"]), "broke": sum(res.get(t) != "passed" for t in check["must_keep"])}


def check_tasks(ft, tasks, cache_path=None, jobs=4, on_done=None) -> dict:
    """{sha: check}, remembered in cache_path (the answer does not depend on any model)."""
    done = {}
    if cache_path and os.path.exists(cache_path):
        with open(cache_path, encoding="utf-8") as f:
            done = json.load(f)
    todo = [t for t in tasks if t["sha"] not in done]       # an image or rule change needs a new file: delete the old one
    with ThreadPoolExecutor(jobs) as pool:
        for t, c in zip(todo, pool.map(ft.check, todo)):
            done[t["sha"]] = c
            if on_done:
                on_done(t, c)
    if cache_path and todo:
        with open(cache_path, "w", encoding="utf-8") as f:
            json.dump(done, f, indent=1)
    return {t["sha"]: done[t["sha"]] for t in tasks}


def judge_rows(ft, rows, arms, checks, jobs=4):
    """Adds row["tests"] = {arm: judgement} to every kbcompare row whose real tests can judge it (None for the others).
    Arms that wrote the same patch are run once."""
    todo = {}
    for r in rows:
        r["tests"] = {} if checks[r["task"]["sha"]]["env"] else None
        for a in arms if r["tests"] is not None else ():
            todo.setdefault((r["task"]["sha"], r["preds"][a].get("patch")), []).append((r, a))
    with ThreadPoolExecutor(jobs) as pool:
        for users, got in zip(todo.values(), pool.map(lambda key: ft.judge(checks[key[0]], key[1]), todo)):
            for r, a in users:
                r["tests"][a] = got


def score_by_tests(ft, res, cache_path=None, jobs=4, on_done=None) -> dict:
    """Test-based scores of a kbcompare result (live or saved): fills tasks[].tests and scores[].solved, returns the summary."""
    from .kbcompare import PAIRS, paired
    rows, arms = res["tasks"], res["run"]["arms"]
    checks = check_tasks(ft, [r["task"] for r in rows], cache_path, jobs, on_done)
    judge_rows(ft, rows, arms, checks, jobs)
    for r in rows:
        for a in arms if r["tests"] else ():
            r["scores"][a]["solved"] = float(r["tests"][a]["solved"])
    used = [r for r in rows if r["tests"] and all(r["answered"][a] for a in arms)]
    why = {}
    for c in checks.values():
        if not c["env"]:
            why[c["why"]] = why.get(c["why"], 0) + 1
    # the same tasks by line overlap, to see whether the two scores agree
    overlap = {a: round(sum(r["scores"][a]["patch_f1"] for r in used) / len(used), 3) for a in arms} if used else {}
    out = {"tasks": len(rows), "runnable": sum(bool(c["env"]) for c in checks.values()), "used": len(used), "not_runnable": why,
           "solved": {a: sum(r["tests"][a]["solved"] for r in used) for a in arms}, "patch_f1_same_tasks": overlap,
           "broke_other_tests": {a: sum(bool(r["tests"][a].get("broke")) for r in used) for a in arms},
           "errors": {a: sum(bool(r["tests"][a]["why"]) and r["tests"][a]["why"] != "no patch" for r in used) for a in arms},
           "pairs": {f"{a} vs {b}": paired(used, a, b, "solved") for a, b in PAIRS if a in arms and b in arms} if used else {}}
    res["summary"]["tests"] = out
    return out


def render_tests(s) -> str:
    out = [f"\n== FIXES JUDGED BY THE REAL FIX'S TESTS ==  {s['runnable']} of {s['tasks']} tasks have tests that can judge, {s['used']} answered in every arm"]
    out += [f"  left out: {n} ({why})" for why, n in sorted(s["not_runnable"].items(), key=lambda x: -x[1])]
    if s["used"]:
        out.append("")
        for a, n in s["solved"].items():
            out.append(f"  {a:<17} solved {n:>3} of {s['used']} ({n / s['used']:.0%}), broke other tests {s['broke_other_tests'][a]}, "
                       f"could not run {s['errors'][a]}, patch_f1 on the same tasks {s['patch_f1_same_tasks'][a]:.3f}")
        out.append("  per-task difference in the solved share (95% interval; tasks better / worse / same)")
        out += [f"  {k:<29} {p['diff']:+.3f}  [{p['ci95'][0]:+.3f}, {p['ci95'][1]:+.3f}]  {p['better']} / {p['worse']} / {p['same']}" for k, p in s["pairs"].items()]
    return "\n".join(out)
