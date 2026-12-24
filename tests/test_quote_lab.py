from types import SimpleNamespace

import pytest

from api.diagnosis import attach_timings, check_timing_conflict, profile_for
from api.request_evidence import explain_requests
from api.request_features import EXTENDED_METRICS


def minute(local=.01, remote=.01):
    return dict(request_rate=3, latency_seconds=local+remote+.002, error_rate=0,
                processing_duration_seconds=local, dependency_duration_seconds=remote)


def finding(during):
    evidence = explain_requests([minute()] * 3, during)
    assert evidence["status"] == "observed"
    return evidence["findings"][0]


@pytest.mark.parametrize("local,remote,signal", [
    (.06, .01, "processing_duration_seconds"),
    (.01, .06, "dependency_duration_seconds"),
])
def test_same_latency_different_evidence(local, remote, signal):
    result = finding([minute(local, remote)] * 2 + [minute()] * 3)
    assert result["timing_signal"] == signal
    assert result["timing_minutes"] == [1, 2]


def test_equal_or_changing_delays_do_not_force_a_cause():
    assert "timing_signal" not in finding([minute(.04, .04)] * 5)
    assert "timing_signal" not in finding([minute(.06)] * 2 + [minute(.01, .06)] * 3)


def test_local_processing_conflict_withholds_without_changing_raw_result():
    raw = {"status": "experimental", "candidates": [{"fault_type": "network delay", "score": .825}]}
    evidence = {"findings": [finding([minute(.06)] * 5)]}
    checked = check_timing_conflict(raw, evidence)
    assert checked["status"] == "inconclusive" and not checked["candidates"]
    assert raw["status"] == "experimental" and raw["candidates"]
    assert check_timing_conflict(raw, {}) == raw
    assert check_timing_conflict({"status": "outside_training_range"}, evidence)["status"] == "outside_training_range"


def test_missing_or_inconsistent_timings_preserve_generic_slowdown():
    during = [minute(.06) for _ in range(5)]
    during[0]["dependency_duration_seconds"] = .5
    assert "timing_signal" not in finding(during)
    del during[0]["dependency_duration_seconds"]
    assert "timing_signal" not in finding(during)


@pytest.mark.parametrize("problem", ["duplicate", "missing", "unstable", "nonfinite", None])
def test_optional_timings_do_not_change_classifier_inputs(problem):
    gauges, timing = profile_for("quote-lab-a")
    assert set(gauges) == set(EXTENDED_METRICS)
    assert not set(timing).intersection(gauges)
    assert profile_for("fault-lab-request-a")[1] is None
    samples = [dict(name=name, labels={}, value=.02, collected_at=t)
               for t in (1, 2) for name in timing.values()]
    if problem == "duplicate":
        samples.append(samples[0])
    elif problem == "missing":
        samples.pop()
    elif problem == "unstable":
        samples[-1]["labels"] = {"route": "different"}
    elif problem == "nonfinite":
        samples[-1]["value"] = float("nan")
    cursor = SimpleNamespace(execute=lambda *_: None, fetchall=lambda: samples)
    selected = [{"request_rate": 1}, {"request_rate": 2}]
    attach_timings(cursor, 1, timing, {}, [1, 2], selected)
    for i, row in enumerate(selected, 1):
        assert row["request_rate"] == i
        assert set(row) - {"request_rate"} == (set() if problem else set(timing))
