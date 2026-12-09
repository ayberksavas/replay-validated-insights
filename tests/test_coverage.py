"""Coverage report: bug types, reach accounting and the review-budget curve add up."""
from conftest import ts
from timemachine.coverage import bug_coverage, classify, render
from timemachine.evaluate import replay_incremental
from timemachine.groundtruth import DAY, Oracle

TIMES = list(range(ts("2020-02-01T00:00:00Z"), ts("2020-12-15T00:00:00Z"), 30 * DAY))


def test_coverage_adds_up(history):
    db, repo = history
    res = replay_incremental(db, repo, ["random", "kb_heuristic"], TIMES, window_days=60)
    cov = bug_coverage(db, repo, res, window_days=60, budgets=(0.2, 1.0))
    positives = sum(s.get("positives_risky", 0) for s in res["steps"])
    assert positives and cov["positives"] == positives
    assert sum(v["bugs"] for v in cov["by_category"].values()) == positives
    for v in cov["by_category"].values():
        assert all(0 <= v[p]["caught"] <= v["bugs"] for p in ("random", "kb_heuristic"))
    full = cov["budget_curve"]["points"][-1]
    assert full["review_share"] == 1.0 and full["kb_heuristic"] == 1.0 and full["random"] == 1.0   # reviewing all catches all reachable
    r = cov["reach"]
    assert r["reachable"] + r.get("introduced_before_lookback", 0) + r.get("introduced_after_T", 0) + r.get("introducer_not_in_store", 0) == r["introducers"]
    assert "recall by bug type" in render(cov)


def test_classify_uses_files_then_message(history):
    db, repo = history
    o = Oracle(db, repo)
    fix = next(r for r in o.fix_commits(0, 1 << 40) if r["message"].startswith("Fix crash"))
    assert classify(o, fix) == "crash/exception"
