"""The Writer's test-based check on a seeded bug: a commit breaks add(), a later commit fixes it.

The Writer (in the sandbox) gets the flagged commit and, through the host's LLM gateway, a test from a
fake Claude. Its first test does not run (syntax error); the host sends the error back and the revised
test is run in a locked-down container: passes at the parent, fails at T (bug present), passes at the
fix -> "confirmed". Skipped when Docker is not available."""
import json
import os
import subprocess
import tempfile
from types import SimpleNamespace

import pytest

from conftest import ts
from timemachine.groundtruth import DAY
from timemachine.ingest_git import ingest_git
from timemachine.llm import LLMGateway
from timemachine.verify import docker_ok

BROKEN = "def test_add(:\n    pass\n"
GOOD = "from calc import add\n\ndef test_add_sums_two_numbers():\n    assert add(2, 3) == 5\n"


class FakeClaude:
    def __init__(self):
        self.prompts = []
        self.beta = SimpleNamespace(messages=self)
        self.messages = self

    def create(self, **kw):
        user = kw["messages"][0]["content"]
        self.prompts.append(user)
        code = GOOD if "DID NOT RUN" in user else BROKEN
        out = {"code": code, "target": "calc.add", "why": "the refactor changed + to -"}
        usage = SimpleNamespace(input_tokens=300, output_tokens=60, cache_creation_input_tokens=0, cache_read_input_tokens=0)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=json.dumps(out))], stop_reason="end_turn", usage=usage)


@pytest.fixture
def seeded():
    d = tempfile.mkdtemp()

    def commit(msg, body, date):
        os.makedirs(f"{d}/src", exist_ok=True)
        open(f"{d}/src/calc.py", "w").write(body)
        env = {**os.environ, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
        subprocess.run(["git", "-C", d, "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", d, "commit", "-qm", msg], check=True, env=env, capture_output=True)

    subprocess.run(["git", "-C", d, "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", d, "config", "user.email", "a@b.c"], check=True)
    subprocess.run(["git", "-C", d, "config", "user.name", "a"], check=True)
    commit("Add calculator", "def add(a, b):\n    return a + b\n", "2021-01-05T10:00:00Z")
    commit("Refactor add for speed", "def add(a, b):\n    return a - b\n", "2021-02-10T10:00:00Z")
    commit("Fix add returning the difference", "def add(a, b):\n    return a + b\n", "2021-04-01T10:00:00Z")
    db = os.path.join(d, "..", f"seed{os.path.basename(d)}.db")
    ingest_git(d, db)
    return db, d


class FakeRunner:
    """Stands in for the container: compiles the test (a syntax error = "error") and evaluates add() from the
    tree of the requested commit, read with git, instead of running pytest in Docker."""
    def __init__(self, repo):
        self.repo, self.runs = repo, 0

    def run(self, sha, code):
        self.runs += 1
        try:
            compile(code, "t.py", "exec")
        except SyntaxError as e:
            return {"status": "error", "output": f"E   SyntaxError: {e}"}
        src = subprocess.run(["git", "-C", self.repo, "show", f"{sha}:src/calc.py"], capture_output=True, text=True).stdout
        ns = {}
        exec(src, ns)
        return {"status": "pass" if ns["add"](2, 3) == 5 else "fail", "output": ""}


def test_writer_loop_without_docker(seeded):
    """Everything but the container: the in-sandbox TestWriter, the error -> revision round trip, the outcome
    logic against parent / T / real fix, and no future text in any prompt."""
    from timemachine.groundtruth import Oracle
    from timemachine.sandbox.host import SandboxHost
    from timemachine.verify import verify_commits
    db, repo = seeded
    fake = FakeClaude()
    llm = LLMGateway(model="claude-haiku-5-5", client=fake, mode="live")
    T = ts("2021-02-20T00:00:00Z")
    oracle = Oracle(db, repo)
    refactor = next(r["sha"] for r in oracle.db.execute("SELECT sha, message FROM commits") if r["message"].startswith("Refactor"))
    runner = FakeRunner(repo)
    with SandboxHost(db, repo, "kb_heuristic", system={"title": "seed"}, llm=llm) as h:
        h.advance(T, snapshot=True)
        rows = verify_commits(h, runner, oracle, repo, T, [refactor], window_days=120)
        later = next(r["sha"] for r in oracle.db.execute("SELECT sha, message FROM commits") if r["message"].startswith("Fix add"))
        with pytest.raises(Exception, match="not visible"):
            h.write_test(later)                                       # a commit after T: refused in the sandbox
    r = rows[0]
    assert r["revised"] and r["outcome"] == "confirmed" and (r["at_parent"], r["at_T"], r["at_fix"]) == ("pass", "fail", "pass")
    assert len(fake.prompts) == 2 and "SyntaxError" in fake.prompts[1]
    assert "Fix add" not in "".join(fake.prompts) and "return a - b" in fake.prompts[0]   # the diff at T, nothing later


@pytest.mark.skipif(not docker_ok(), reason="Docker is not running")
def test_writer_test_reproduces_and_fix_confirms(seeded):
    from timemachine.watch import watch
    db, repo = seeded
    fake = FakeClaude()
    llm = LLMGateway(model="claude-haiku-5-5", client=fake, mode="live")
    T = ts("2021-02-20T00:00:00Z")
    res = watch(db, repo, [T], window_days=120, llm=llm, verify_top=1, lookback_days=30)
    rows = res["verification"]["tests"]
    assert len(rows) == 1
    r = rows[0]
    assert r["revised"] and r["code"] == GOOD                     # the broken first test went back with its error
    assert (r["at_parent"], r["at_T"], r["at_fix"]) == ("pass", "fail", "pass")
    assert r["outcome"] == "confirmed"
    assert "DID NOT RUN" in fake.prompts[1] and "SyntaxError" in fake.prompts[1]
    assert "Fix add" not in "".join(fake.prompts)                  # the fix (after T) never reached the prompt
