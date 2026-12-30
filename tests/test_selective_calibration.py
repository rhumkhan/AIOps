from types import SimpleNamespace

import numpy as np
import pytest

from ml.calibrate_selective import CLASSES, inner_folds, summarize
from ml.train_selective_diagnosis import COLUMNS, HEALTHY, UNKNOWN, apply_checks


def test_calibration_pairs_never_share_a_run_with_inner_training():
    groups = np.repeat([f"run-{i}" for i in range(6)], 2*len(CLASSES))
    targets = [label for c in CLASSES for label in (HEALTHY, c)] * 6
    seen = []
    for train, valid in inner_folds(groups, targets):
        assert set(groups[train]).isdisjoint(groups[valid])
        assert set(train) | set(valid) == set(range(len(groups)))
        seen.extend(valid)
    assert sorted(seen) == list(range(len(groups)))


def test_inner_training_requires_every_class():
    with pytest.raises(ValueError, match="Missing training class"):
        inner_folds(["a", "b", "c"], [HEALTHY, UNKNOWN, HEALTHY])


def case(truth, predicted, decision):
    p = np.zeros(len(CLASSES))
    p[CLASSES.index(predicted)] = 1.
    return dict(truth=truth, raw=dict(probabilities=p.tolist(), decision=decision,
                                      cause=None if decision in (HEALTHY, UNKNOWN) else decision))


def test_probability_metrics_do_not_drop_abstentions_or_confident_errors():
    rows = [case(HEALTHY, HEALTHY, HEALTHY), case("code error", HEALTHY, UNKNOWN)]
    metrics = summarize(rows, "raw")
    assert metrics["top_correct"] == 1
    assert metrics["brier"] == 1 and metrics["ece"] == .5
    assert metrics["bins"][0]["count"] == 2
    assert metrics["withheld"] == 1 and metrics["false_healthy"] == 0
    assert np.isfinite(metrics["log_loss"]) and metrics["log_loss"] > 10


def test_false_causes_and_false_healthy_are_distinct():
    rows = [case(HEALTHY, "code error", "code error"), case("SQLite delay", HEALTHY, HEALTHY)]
    metrics = summarize(rows, "raw")
    assert metrics["wrong_causes"] == metrics["false_healthy"] == 1
    rows[0]["raw"]["probabilities"][0] = float("nan")
    with pytest.raises(ValueError, match="probability"):
        summarize(rows, "raw")


def test_high_healthy_score_cannot_override_unseen_client_errors():
    x = np.zeros(len(COLUMNS))
    x[COLUMNS.index("client_error_change")] = .2
    bundle = dict(model=SimpleNamespace(classes_=np.array(CLASSES)),
                  lower=np.zeros_like(x), upper=np.zeros_like(x))
    scores = np.zeros(len(CLASSES))
    scores[CLASSES.index(HEALTHY)] = .875
    scores[CLASSES.index(UNKNOWN)] = .125
    result = apply_checks(bundle, x, scores)
    assert result["first"] == HEALTHY and result["outside_range"] == ["client_error_change"]
    assert result["decision"] == UNKNOWN and result["cause"] is None
