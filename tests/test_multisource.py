from collections import Counter

import numpy as np
import pytest

from api.request_features import EXTENDED_COLUMNS
from ml.compare_multisource import classifiers, compare, distribution, folds, lab_data, lab_control


@pytest.mark.parametrize("local", [True, False])
@pytest.mark.parametrize("mixed", [True, False])
def test_whole_groups_are_held_out(local, mixed):
    groups = np.repeat(["day/1", "day/2", "run/1", "run/2"], 2)
    tested = []
    for train, held in folds(groups, 4, local, mixed):
        assert not set(groups[train]) & set(groups[held])
        expected = set(range(8 if mixed else 4)) - set(held)
        assert set(train) == expected
        tested.extend(held)
    assert Counter(tested) == Counter(range(4, 8) if local else range(4))


def test_local_inputs_are_paired_and_identifiers_are_excluded():
    rows = []
    for run in ("a", "b"):
        for label in ("code error", "network delay"):
            values = dict.fromkeys(EXTENDED_COLUMNS, 0.)
            values["server_error_rate.max"] = .1 if label == "code error" else 0.
            rows.append(dict(run=run, label=label, features=values))
    x, y, runs = lab_data(rows, ["a", "b"])
    assert x.shape == (4, 46)
    assert lab_control(x, y, runs)["raw_correct"] == 4
    with pytest.raises(ValueError, match="fault labels"):
        lab_data(rows[:-1], ["a", "b"])
    rows[0]["features"]["run_id"] = 1
    with pytest.raises(ValueError, match="columns"):
        lab_data(rows, ["a", "b"])


def test_class_distribution_separates_sources():
    assert distribution(["a", "b", "b", "a"], 3) == {
        "a": {"benchmark": 1, "local": 1, "total": 2},
        "b": {"benchmark": 2, "local": 0, "total": 2},
    }


@pytest.mark.parametrize("algorithm", list(classifiers()))
def test_algorithms_use_training_bounds_and_score_every_local_case(algorithm):
    groups = np.repeat(["day/1", "day/2", "run/1", "run/2"], 2)
    y = np.tile(["a", "b"], 4)
    x = np.ones((8, len(EXTENDED_COLUMNS)))
    x[4, 0] = 100
    stats = compare(x, y, groups, list(range(8)), 4, True, True, algorithm)
    assert sorted(r["case"] for r in stats["cases"]) == [4, 5, 6, 7]
    assert stats["statuses"]["outside_range"] == 1
    assert next(r for r in stats["cases"] if r["case"] == 4)["status"] == "outside_range"
