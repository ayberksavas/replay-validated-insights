from timemachine.evaluate import summarize


def test_empty_points_are_not_scored_as_zero():
    # only points that had positives are appended by replay(); summarize averages exactly those
    rows = {"risky": [(0.5, 0.5, 0.5, 10, 2)], "tests": [], "dups": []}
    out = summarize(rows, [], "x")
    assert out["output1_risky_change"]["f1"] == 0.5 and out["output1_risky_change"]["replay_points"] == 1
    assert out["output2_missing_tests"]["f1"] is None


def test_pooled_counts_quiet_steps_as_false_alarms():
    from timemachine.metrics import pool_step, pooled
    # step A: 10 candidates, 2 flagged, 1 bug found; step B: quiet (no bugs) but 2 flagged anyway
    steps = [pool_step({"a", "b"}, {"a"}, 10), pool_step({"c", "d"}, set(), 10)]
    out = pooled(steps)
    assert out["precision"] == 0.25 and out["recall"] == 1.0          # 1 hit / 4 flags, not 1 / 2
    assert out["base_rate"] == 0.05 and out["steps"] == 2 and out["steps_with_positives"] == 1
    assert out["random_precision"] == 0.05 and out["lift"] == 5.0     # a random 2-of-10 flagger expects 0.1 hits
    macro = summarize({"risky": [(0.5, 1.0, 2 / 3, 10, 1)], "tests": [], "dups": [], "risky_pool": steps}, [], "x")
    assert macro["output1_risky_change"]["precision"] == 0.5          # the old number ignores the quiet step
    assert macro["output1_risky_change"]["pooled"]["precision"] == 0.25


def test_pooled_from_saved_steps():
    from timemachine.metrics import pooled_from_steps
    st = [{"T": 1, "candidates": 10, "n_top": 2, "positives_risky": 1,
           "by_predictor": {"p": {"risky": [{"sha": "a", "bug_fixed_at": 5}, {"sha": "b", "bug_fixed_at": None}]}}},
          {"T": 2, "candidates": 10, "n_top": 2, "positives_risky": 0,
           "by_predictor": {"p": {"risky": [{"sha": "c", "bug_fixed_at": None}, {"sha": "d", "bug_fixed_at": None}]}}}]
    assert pooled_from_steps(st, "p", "risky")["precision"] == 0.25
