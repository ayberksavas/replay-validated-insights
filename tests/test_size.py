"""Size-only baseline and same-size score: how much of a predictor's success is just 'big commits look risky'."""
import json
import random

from conftest import ts
from timemachine import metrics
from timemachine.evaluate import replay_incremental
from timemachine.groundtruth import DAY
from timemachine.metrics import code_sizes, same_size
from timemachine.store import connect

TIMES = list(range(ts("2020-02-01T00:00:00Z"), ts("2020-12-15T00:00:00Z"), 60 * DAY))


def test_a_predictor_that_only_sees_size_is_exposed():
    # one big buggy commit; clean ones: one as big, two small
    sizes = {"bug": 100, "big": 100, "s1": 5, "s2": 3}
    out = same_size([(dict(sizes), {"bug"}, sizes)])            # score = size
    assert out["any_size"] == round(2.5 / 3, 3)                 # looks great against everything...
    assert out["score"] == 0.5 and out["pairs"] == 1            # ...and knows nothing against the commit of its size


def test_a_predictor_that_reads_the_code_is_rewarded():
    sizes = {"bug": 50, "c1": 60, "c2": 40, "huge": 5000}
    scores = {"bug": 9, "c1": 2, "c2": 1, "huge": 10}           # wrong about the huge one, right at equal size
    out = same_size([(scores, {"bug"}, sizes)])
    assert out["score"] == 1.0 and out["pairs"] == 2 and out["any_size"] == round(2 / 3, 3)


def test_pairs_never_cross_steps_and_need_code():
    sizes = {"bug": 10, "clean": 10}
    assert same_size([({"bug": 1}, {"bug"}, sizes), ({"clean": 0}, set(), sizes)]) is None   # not seen together
    assert same_size([({"bug": 1, "docs": 0}, {"bug"}, {"bug": 10})]) is None                # docs-only: no code size
    assert same_size([]) is None


def test_random_scores_are_a_coin_flip():
    rng = random.Random(1)
    steps = []
    for s in range(40):
        shas = [f"{s}-{i}" for i in range(20)]
        sizes = {x: rng.randint(1, 300) for x in shas}
        steps.append(({x: rng.random() for x in shas}, set(shas[:3]), sizes))
    out = same_size(steps)
    assert out["ci95"][0] < 0.5 < out["ci95"][1] and abs(out["score"] - 0.5) < 0.08
    assert out == same_size(steps)                              # the interval is reproducible


def test_largest_change_ranks_by_code_lines_in_the_sandbox(history):
    db, repo = history
    res = replay_incremental(db, repo, ["largest_change"], TIMES, window_days=180, lookback_days=60)
    sizes = code_sizes(connect(db), [r[0] for r in connect(db).execute("SELECT sha FROM commits")])
    docs = [r[0] for r in connect(db).execute("SELECT sha FROM commits WHERE message LIKE 'Document options%'")]
    assert docs and docs[0] not in sizes                        # a docs-only commit has no code size
    scored = [s for s in res["steps"] if s["candidates"]]
    for st in scored:
        got = [sizes.get(x, -1) for x in st["by_predictor"]["largest_change"]["ranking"]]
        assert got == sorted(got, reverse=True)
        assert st["sizes"] == {x: sizes[x] for x in st["by_predictor"]["largest_change"]["ranking"] if x in sizes}
    o1 = res["results"][0]["output1_risky_change"]
    assert o1["same_size"] and 0 <= o1["same_size"]["score"] <= 1


def test_saved_runs_can_be_rescored(history, tmp_path, capsys):
    db, repo = history
    res = replay_incremental(db, repo, ["random", "kb_heuristic"], TIMES, window_days=180, lookback_days=60)
    own = replay_incremental(db, repo, ["largest_change"], TIMES, window_days=180, lookback_days=60)["results"][0]["output1_risky_change"]
    rows, pooled = metrics.saved_size_report(res["steps"], ["random", "kb_heuristic"])
    assert [n for n, _ in rows] == ["largest_change (added)", "random*", "kb_heuristic*"]
    assert rows[0][1] == own["same_size"] and pooled == own["pooled"]   # same numbers as really running the baseline

    old = json.loads(json.dumps(res))                           # a run saved before sizes were logged
    for st in old["steps"]:
        st.pop("sizes", None)
    assert metrics.saved_size_report(old["steps"], ["random"]) == ([], None)
    assert metrics.saved_size_report(old["steps"], ["random", "kb_heuristic"], connect(db)) == (rows, pooled)

    f = tmp_path / "run.json"
    f.write_text(json.dumps(old), encoding="utf-8")
    metrics.main([str(f)])
    assert "pass the repo's store with --db" in capsys.readouterr().out
    metrics.main([str(f), "--db", db])
    out = capsys.readouterr().out
    assert "same-size ranking" in out and "largest_change (added)" in out

    own_run = replay_incremental(db, repo, ["largest_change"], TIMES, window_days=180, lookback_days=60)
    reported = {"largest_change": own_run["results"][0]["output1_risky_change"]["same_size"]}
    rows, _ = metrics.saved_size_report(own_run["steps"], ["largest_change"], reported=reported)
    assert rows == [("largest_change", reported["largest_change"])]          # a run's own number is used as is
