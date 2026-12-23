"""Meta-change-aware SZZ: a reformat or a move does not take the blame for a bug it only carried along."""
import os
import subprocess

import pytest
from conftest import ts
from timemachine.gitutil import is_meta_change, szz_introducers
from timemachine.groundtruth import Oracle
from timemachine.ingest_git import ingest_git
from timemachine.sandbox.host import SandboxHost
from timemachine.store import connect

HELPER = ["def helper(values, factor):\n",
          "    total_value = sum(item * factor for item in values)\n",
          "    average_value = total_value / len(values)\n",
          "    rounded_value = round(average_value, 3)  # keep three digits\n",
          "    return rounded_value\n", "\n"]


def _repo(tmp_path, name, commits):
    d = str(tmp_path / name)
    os.makedirs(d)

    def git(*a, date="2020-01-01T00:00:00Z"):
        env = {**os.environ, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
        subprocess.run(["git", "-C", d, *a], check=True, env=env, capture_output=True)

    git("init", "-q", "-b", "main"); git("config", "user.email", "a@b.c"); git("config", "user.name", "a")
    shas = {}
    for msg, date, files in commits:
        for p, body in files.items():
            full = os.path.join(d, p)
            if body is None:
                os.remove(full)
                continue
            os.makedirs(os.path.dirname(full), exist_ok=True)
            open(full, "w").write(body)
        git("add", "-A", date=date); git("commit", "-qm", msg, date=date)
        shas[msg] = subprocess.run(["git", "-C", d, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    return d, shas


@pytest.fixture
def reformatted(tmp_path):
    old = "def parse(spec):\n    if ':' in spec:\n        return spec.split(':')\n    return [spec]\n"
    black = 'def parse(spec):\n    if ":" in spec:\n        return spec.split(":")\n    return [spec]\n'
    fixed = 'def parse(spec):\n    if spec and ":" in spec:\n        return spec.split(":")\n    return [spec]\n'
    return _repo(tmp_path, "fmt", [("Add parser", "2020-01-01T00:00:00Z", {"src/p.py": old}),
                                   ("Reformat with black", "2020-02-01T00:00:00Z", {"src/p.py": black}),
                                   ("Fix crash on empty spec", "2020-03-01T00:00:00Z", {"src/p.py": fixed})])


@pytest.fixture
def moved(tmp_path):
    other = "def other():\n    return 1\n"
    fixed = [l.replace("round(average_value, 3)", "round(average_value, 2)") for l in HELPER]
    return _repo(tmp_path, "mv", [("Add helper", "2020-01-01T00:00:00Z", {"src/a.py": "".join(HELPER) + other}),
                                  ("Move helper to b", "2020-02-01T00:00:00Z", {"src/a.py": other, "src/b.py": "".join(HELPER)}),
                                  ("Fix rounding in helper", "2020-03-01T00:00:00Z", {"src/b.py": "".join(fixed)})])


def test_reformat_is_skipped(reformatted):
    d, s = reformatted
    assert is_meta_change(d, s["Reformat with black"]) and not is_meta_change(d, s["Add parser"])
    assert szz_introducers(d, s["Fix crash on empty spec"]) == {s["Reformat with black"]}      # basic SZZ: the reformat
    assert szz_introducers(d, s["Fix crash on empty spec"], meta=True) == {s["Add parser"]}    # meta: who wrote it


def test_move_is_followed(moved):
    d, s = moved
    assert is_meta_change(d, s["Move helper to b"])
    assert szz_introducers(d, s["Fix rounding in helper"]) == {s["Move helper to b"]}
    assert szz_introducers(d, s["Fix rounding in helper"], meta=True) == {s["Add helper"]}


def test_a_real_change_is_never_skipped(moved):
    d, s = moved
    assert not is_meta_change(d, s["Fix rounding in helper"])        # one value changed: a logic change


def test_oracle_and_sandbox_use_the_same_rule(reformatted, tmp_path):
    d, s = reformatted
    db = str(tmp_path / "fmt.db")
    ingest_git(d, db)
    fix = s["Fix crash on empty spec"]
    T0, T1 = ts("2020-01-15T00:00:00Z"), ts("2020-12-01T00:00:00Z")
    assert set(Oracle(db, d).buggy_commits(T0, 180)) == {s["Reformat with black"]}
    assert set(Oracle(db, d, szz="meta").buggy_commits(T0, 180)) == {s["Add parser"]}
    for rule, want in (("basic", s["Reformat with black"]), ("meta", s["Add parser"])):
        with SandboxHost(db, d, "kb_heuristic", szz=rule) as h:
            h.advance(T1)
            assert h._serve({"rpc": "introducers", "sha": fix})["result"] == [want]
    with pytest.raises(ValueError):
        Oracle(db, d, szz="fancy")
