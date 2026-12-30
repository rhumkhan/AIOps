import csv
from datetime import datetime, timedelta, timezone

import pytest

from api.operational_evidence import GAUGES, COUNTERS
from api.request_evidence import explain_requests
from api.request_features import EXTENDED_METRICS, summarize
from ml.evaluate_diversity_lab import COLUMNS, features, validate, write_dataset
from scenarios.diversity_target import FAULTS
from scenarios.run_request_lab import diversity_faults


def test_rotation_covers_every_fault_on_every_endpoint():
    for service in diversity_faults(0):
        assert {diversity_faults(i)[service] for i in range(8)} == set(FAULTS)


def sample(**changes):
    values = dict.fromkeys((*GAUGES, *COUNTERS, *EXTENDED_METRICS), 0.)
    values.update(request_rate=2, response_rate=2, latency_seconds=.02,
                  dependency_duration_seconds=.005, processing_duration_seconds=.01,
                  max_latency_seconds=.2)
    values.update(changes)
    return values


@pytest.mark.parametrize("signal", ["database_duration_seconds", "handler_cpu_seconds"])
def test_latency_needs_corroboration(signal):
    high = sample(latency_seconds=.08, processing_duration_seconds=.07, **{signal: .06})
    result = explain_requests([sample()]*3, [high, high]+[sample()]*3)
    assert result["findings"][0]["operational_signals"] == {signal: [1, 2]}
    high.update(processing_duration_seconds=.01, dependency_duration_seconds=.07)
    result = explain_requests([sample()]*3, [high, high]+[sample()]*3)
    assert "operational_signals" not in result["findings"][0]


@pytest.mark.parametrize("signal", COUNTERS)
def test_incrementing_counter_and_reset(signal):
    rows = [sample(error_rate=.25, **{signal: n}) for n in [10, 11, 12, 12, 12]]
    evidence = explain_requests([sample()]*3, rows)
    assert evidence["findings"][0]["operational_signals"] == {signal: [2, 3]}
    rows[-1][signal] = 0
    evidence = explain_requests([sample()]*3, rows)
    assert signal not in evidence["operational_metrics"]
    assert "operational_signals" not in evidence["findings"][0]


def test_ambiguous_evidence_keeps_both_signals():
    row = sample(error_rate=.3, buffer_usage_ratio=1, dependency_error_rate=.3)
    finding = explain_requests([sample()]*3, [row]*5)["findings"][0]
    assert set(finding["operational_signals"]) == {"buffer_usage_ratio", "dependency_error_rate"}
    assert "unclear" in finding["possible_cause"]


def test_features_exclude_metadata_and_reject_incomplete_measurements():
    minute = sample()
    evidence = explain_requests([minute]*3, [minute]*5)
    data = dict(request_evidence=evidence, complete_minutes=5, failed_scrapes=0,
                request_summaries={k: summarize([minute[k]]*5) for k in EXTENDED_METRICS})
    expected = features(data)
    assert len(expected) == 56
    data.update(label="anything", incident_id=9)
    assert features(data) == expected
    del evidence["operational_metrics"]["worker_restarts_total"]
    assert features(data) is None


def test_reject_partial_or_mixed_runs():
    now = datetime.now(timezone.utc)
    rows = [dict(service_id=i, fault_type=fault, start_time=now, end_time=now+timedelta(seconds=150),
                 run_id="a") for i, fault in enumerate(FAULTS)]
    validate(rows)
    with pytest.raises(ValueError):
        validate(rows[:-1])
    rows[2]["run_id"] = "b"
    with pytest.raises(ValueError):
        validate(rows)


def test_export_separates_numeric_features_from_labels(tmp_path):
    row = dict(split_group_id="r1", label="code error", fault_type="code error", service="a",
               fault_label_id=8, incident_id=16, window_start="start", window_end="end",
               features=dict.fromkeys(COLUMNS, .2))
    report = {"run_id": "r1", "stored": 1}
    write_dataset([row], report, tmp_path)
    with (tmp_path/"diversity_lab_r1_features.csv").open() as f:
        matrix = list(csv.reader(f))
    assert tuple(matrix[0]) == COLUMNS and len(matrix[1]) == 56
    assert set(map(float, matrix[1])) == {.2}
    with (tmp_path/"diversity_lab_r1_labels.csv").open() as f:
        labels = next(csv.DictReader(f))
    assert labels["label"] == "code error" and labels["row_index"] == "0"
    row["features"][COLUMNS[0]] = float("nan")
    with pytest.raises(ValueError):
        write_dataset([row], report, tmp_path)
    row["features"][COLUMNS[0]] = .2
    row["split_group_id"] = "other"
    with pytest.raises(ValueError):
        write_dataset([row], report, tmp_path)
