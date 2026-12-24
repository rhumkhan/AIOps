import numpy as np
import pytest

from ml.validate_service_transfer import decision, splits, summary, targets
from api.diagnosis import check_applicability, diagnosis_config, rank_vector


def test_service_constraints_never_promote_lower_scores():
    _, _, blocked = diagnosis_config("quote-lab-a")
    raw = dict(status="experimental", candidates=[
        dict(fault_type="pod kill", score=.8), dict(fault_type="network delay", score=.2)])
    checked = check_applicability(raw, blocked)
    assert checked["status"] == "inconclusive" and checked["candidates"] == []
    assert check_applicability(raw, ()) == raw and len(raw["candidates"]) == 2


def test_service_constraints_preserve_compatible_first_choice():
    _, _, blocked = diagnosis_config("fault-lab-request-a")
    raw = dict(status="experimental", candidates=[
        dict(fault_type="code error", score=.7), dict(fault_type="JVM GC", score=.3)])
    assert check_applicability(raw, blocked)["candidates"] == raw["candidates"][:1]
    assert diagnosis_config("unregistered") == (None, None, ())


def test_invalid_input_does_not_reach_model():
    assert rank_vector({}, [np.nan])["status"] == "insufficient_evidence"


def test_target_and_time_blocks_are_disjoint():
    days = np.array(["1", "2", "3", "4", "5", "6", "6"])
    services = [targets(r) for r in (
        {"service": "cart"}, {"service": "other"}, {"source": "cart", "destination": "db"},
        {"service": "price"}, {"service": "db"}, {"service": "payment"}, {"service": ""},
    )]
    seen = []
    for train, test in splits(days, services):
        seen.extend(test)
        for i in test:
            for j in train:
                assert (int(days[i])-1)//2 != (int(days[j])-1)//2
                assert services[i].isdisjoint(services[j])
            if i == 2:
                assert not {0, 4}.intersection(train)
    assert sorted(seen) == list(range(6))
    baseline = list(splits(days, services, hold_services=False))
    assert len(baseline) == 3
    assert sorted(i for _, test in baseline for i in test) == sorted(seen)
    assert any(2 in test and {0, 4}.issubset(train) for train, test in baseline)


@pytest.mark.parametrize("value,score,expected", [
    (np.nan, .99, "missing"), (np.inf, .99, "missing"),
    (1.2, .99, "outside_range"), (.5, .49, "low_score"), (.5, .5, "issued")
])
def test_input_and_score_checks(value, score, expected):
    assert decision(np.array([value]), score, [0], [1], ["metric"]) == expected


def test_withheld_cases_are_counted_but_never_scored_as_issued():
    rows = [dict(status="missing", correct=True, class_in_training=True),
            dict(status="outside_range", correct=False, class_in_training=False)]
    assert summary(rows)["accuracy_issued"] is None
    rows.append(dict(status="issued", correct=False, class_in_training=True))
    result = summary(rows)
    assert result["raw_correct"] == result["wrong_issued"] == result["unseen_class"] == 1
    assert result["coverage"] == 1/3
    assert result["correct_issued"] == 0
