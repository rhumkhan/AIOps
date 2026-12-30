import csv

import numpy as np
import pytest

from ml.train_diversity_model import COLUMNS, EXPECTED, evaluate, fit_offline, metrics, read_pair, splits


def groups():
    faults = sorted(EXPECTED)
    return [dict(split_group_id=str(run), service=f"{handler}-lab-{slot+1}",
                 label=faults[(slot+4*(j+run)) % 8])
            for run in range(4) for j, handler in enumerate(("inventory", "shipping"))
            for slot in range(4)]


@pytest.mark.parametrize("exclude_handler", [False, True])
def test_each_example_held_out_once_without_shared_run(exclude_handler):
    labels = groups()
    seen = []
    for train, test in splits(labels, exclude_handler):
        seen.extend(test)
        for field in ["split_group_id"] + (["service"] if exclude_handler else []):
            assert {labels[i][field] for i in train}.isdisjoint(labels[i][field] for i in test)
        if exclude_handler:
            assert len({labels[i]["service"].split("-")[0] for i in train}) == 1
        assert {labels[i]["label"] for i in train} == EXPECTED
    assert sorted(seen) == list(range(len(labels)))


def test_insufficient_rotations_cannot_pass_as_transfer_test():
    with pytest.raises(ValueError, match="more complete rotations"):
        list(splits(groups()[:16], True))


def test_abstentions_are_counted_separately():
    labels = sorted(EXPECTED)
    score = metrics(labels, [None, labels[2], *labels[2:]])
    assert (score["correct"], score["wrong"], score["withheld"]) == (6, 1, 1)
    assert score["accuracy_issued"] == 6/7
    assert score["correct_fraction"] == 6/8
    assert metrics(labels, [None]*8)["accuracy_issued"] is None


def test_guard_uses_only_training_ranges_and_selected_features():
    labels = groups()
    y = np.array([r["label"] for r in labels])
    x = np.ones((len(y), len(COLUMNS)))
    x[0, -1] = 100
    x[1, 0] = 100
    result = evaluate(x, y, splits(labels, True), "operational", "tree")
    assert result["cases"][0]["outside_range"] == [COLUMNS[-1]]
    assert not result["cases"][0]["issued"]
    assert result["cases"][1]["outside_range"] == []
    bundle = fit_offline(x, y, ["0", "1", "2", "3"], "operational")
    assert bundle["offline_only"] and bundle["model"].n_features_in_ == 10
    np.testing.assert_array_equal(bundle["upper"], x[:, -10:].max(axis=0))


@pytest.mark.parametrize("problem", ["nonfinite", "index", "metadata"])
def test_prevent_invalid_training_inputs(tmp_path, problem):
    with (tmp_path/"demo_features.csv").open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(("service", *COLUMNS[1:]) if problem == "metadata" else COLUMNS)
        writer.writerow([np.inf if problem == "nonfinite" else 0] * len(COLUMNS))
    (tmp_path/"demo_labels.csv").write_text("row_index\n" + ("1" if problem == "index" else "0"))
    with pytest.raises(ValueError):
        read_pair(tmp_path, "demo")
