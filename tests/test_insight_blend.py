import pytest

from timemachine.insight import ClaudeInsight


def test_percentile_ranks_share_ties():
    pct = ClaudeInsight._pct({"a": 1, "b": 5, "c": 5, "d": 9})
    assert pct == {"a": 0.0, "b": 0.5, "c": 0.5, "d": 1.0}


def test_default_order_is_claude_alone_and_blend_mixes_in_the_heuristic():
    h = {"a": 10.0, "b": 5.0, "c": 1.0}               # heuristic: a > b > c
    claude = {"a": 20, "b": 90, "c": 60}              # Claude:    b > c > a
    hn = ClaudeInsight._norm(h)
    ci = ClaudeInsight()
    alone = ci._order(h, claude, hn)
    assert sorted(alone, key=alone.get, reverse=True) == ["b", "c", "a"]
    even = ClaudeInsight(blend=0.5)._order(h, claude, hn)
    assert sorted(even, key=even.get, reverse=True)[0] == "b"          # both rank b high enough
    assert even["a"] > even["c"]                                       # the heuristic pulls a above c
    pure_h = ClaudeInsight(blend=0.0)._order(h, claude, hn)
    assert sorted(pure_h, key=pure_h.get, reverse=True) == ["a", "b", "c"]
    assert sorted(ClaudeInsight(blend=1.0)._order(h, claude, hn).items(), key=lambda kv: -kv[1])[0][0] == "b"


def test_blend_out_of_range_is_refused():
    with pytest.raises(ValueError):
        ClaudeInsight(blend=1.5)
