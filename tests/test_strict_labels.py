"""--labels strict, the largest_change baseline and rescoring of saved runs."""
from conftest import ts
from timemachine.evaluate import replay_incremental
from timemachine.groundtruth import Oracle, NOT_A_FIX, MECHANICAL, MAX_SOURCE_FILES
from timemachine.metrics import pooled_from_steps
from timemachine.rescore import rescore


def test_subject_rules():
    for s in ("Fix code style in outlier_detection", "Fix typo", "TST: Fix cancel workflow for PR", "fix CI", "Fix docs"):
        assert NOT_A_FIX.search(s), s
    for s in ("Fix crash on empty config", "Fix a source of errors in resampled spec WCS", "fix ci_level rounding"):
        assert not NOT_A_FIX.search(s), s
    assert MECHANICAL.search("Spelling (#6524)") and MECHANICAL.search("Reformatting according to flake8")
    assert not MECHANICAL.search("JP-2306: New SOSS datamodel")
    assert MAX_SOURCE_FILES == 50


def test_strict_keeps_real_fixes(history):
    db, repo = history
    a, b = ts("2020-01-01"), ts("2021-01-01")
    keyword = {r["sha"] for r in Oracle(db, repo).fix_commits(a, b)}
    strict = {r["sha"] for r in Oracle(db, repo, "strict").fix_commits(a, b)}
    assert strict and strict <= keyword


def test_rescore_with_keyword_labels_reproduces_the_run(history, tmp_path):
    db, repo = history
    times = [ts("2020-05-01"), ts("2020-08-01")]
    run = replay_incremental(db, repo, ["kb_heuristic", "largest_change"], times, lookback_days=60)
    got = rescore(Oracle(db, repo), run, lookback_days=60)
    for name in ("kb_heuristic", "largest_change"):
        for key in ("risky", "tests"):
            saved = pooled_from_steps(run["steps"], name, key)
            assert (got[name][key]["hits"], got[name][key]["f1"]) == (saved["hits"], saved["f1"])
