"""Regression checks for interrupted labs and paired evaluation."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from ml.evaluate_request_lab import max_poll_gap, validate_injections
from ml.summarize_request_lab import summarize
from scenarios import run_request_lab as runner


@pytest.mark.parametrize("duration", [50, 651, None])
def test_interrupted_pair(duration):
    start = datetime.now(timezone.utc)
    rows = [dict(service_id=i, start_time=start, end_time=start + timedelta(seconds=150))
            for i in range(2)]
    validate_injections(rows)
    rows[1]["end_time"] = start + timedelta(seconds=duration) if duration else None
    with pytest.raises(RuntimeError, match="Interrupted"):
        validate_injections(rows)


def test_sleep_during_collection(monkeypatch):
    clock = iter([0, 1680])
    monkeypatch.setattr(runner, "time", SimpleNamespace(monotonic=lambda: 0, time=lambda: next(clock)))
    with pytest.raises(RuntimeError, match="Collection interrupted"):
        runner.collect(None, [], 150)


@pytest.mark.parametrize("missing,expected", [(range(0), 5), (range(0, 20), 20),
                                             (range(50, 70), 25), (range(290, 321), 35)])
def test_polling_gaps_include_edges(missing, expected):
    start = datetime.now(timezone.utc)
    samples = [start + timedelta(seconds=i) for i in range(0, 321, 5) if i not in missing]
    assert max_poll_gap(start, start + timedelta(seconds=150), samples) == expected


def pair(run):
    rows = []
    for i, fault in enumerate(["network delay", "code error"]):
        decision = {"outcome": "abstained" if i else "not_detected",
                    "model_output": {"status": "inconclusive" if i else "not_detected"}}
        rows.append(dict(label_id=i, service=str(i), fault_type=fault,
                         detection_seconds=5 if i else None, injection_seconds=150, max_poll_gap_seconds=5,
                         resolution_after_removal_seconds=25 if i else None,
                         local_model_sha256="v2", baseline=decision, without_response=decision,
                         **decision))
    return dict(run_id=run, results=rows, baseline={"model_sha256": "a"},
                without_response={"model_sha256": "b"})


def test_missed_cases_count_in_coverage_and_no_rank_means_undefined_accuracy():
    report = pair("a")
    report["results"][1].update(outcome="correct", model_output={"status": "experimental"})
    totals = summarize([report])
    assert totals["detected"] == totals["resolved"] == 1
    assert totals["models"]["v2"]["coverage"] == .5
    assert totals["models"]["v2"]["accuracy_when_ranked"] == 1
    assert totals["models"]["baseline"]["accuracy_when_ranked"] is None


def test_reject_duplicate_runs_and_mixed_models():
    with pytest.raises(ValueError, match="Duplicate"):
        summarize([pair("a"), pair("a")])
    changed = pair("b")
    changed["baseline"]["model_sha256"] = "changed"
    with pytest.raises(ValueError, match="Different model"):
        summarize([pair("a"), changed])


def test_reject_old_unverified_reports():
    report = pair("a")
    del report["results"][1]["injection_seconds"]
    with pytest.raises(ValueError, match="duration"):
        summarize([report])
