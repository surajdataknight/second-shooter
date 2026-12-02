from second_shooter.metrics import score_grouping


def test_counts_merges_and_splits_separately():
    truth = {"a": "X", "b": "X", "c": "X", "d": "Y", "e": "Y", "s": "S"}
    pred = {"a": 1, "b": 1, "c": 2, "d": 2, "e": 2, "s": 3}
    s = score_grouping(truth, pred)
    assert (s.true_pairs, s.predicted_pairs, s.correct_pairs) == (4, 4, 2)
    assert (s.false_merges, s.false_splits) == (2, 2)
    assert (s.mixed_groups, s.fragmented_bursts) == (1, 1)
    assert s.precision == 0.5 and s.recall == 0.5


def test_perfect_and_empty():
    truth = {"a": "X", "b": "X"}
    assert score_grouping(truth, {"a": 1, "b": 1}).precision == 1.0
    lone = score_grouping({"a": "X"}, {"a": 1})
    assert lone.precision is None and lone.recall is None
