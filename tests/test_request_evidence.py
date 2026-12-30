"""Regression checks for symptoms and the independent confidence checks."""

from types import SimpleNamespace

import pytest

from api.diagnosis import rank_vector
from api.request_evidence import explain_requests
from api.request_features import BASELINE_COLUMNS, NO_RESPONSE_COLUMNS, baseline_vector


def minute(**changes):
    return dict({"request_rate": 10, "response_rate": 10, "latency_seconds": .02,
                 "max_latency_seconds": .2, "error_rate": 0, "timeout_rate": 0,
                 "client_error_rate": 0, "server_error_rate": 0}, **changes)


def test_isolated_spikes_do_not_count_as_sustained():
    high = minute(latency_seconds=.08, error_rate=.1)
    result = explain_requests([minute()] * 3, [high, minute(), high, minute(), high])
    assert result["status"] == "no_sustained_change"
    assert not result["findings"]


def test_exact_threshold_and_last_two_minutes():
    normal = minute(error_rate=.02)
    high = minute(latency_seconds=.04, error_rate=.03, server_error_rate=.01)
    result = explain_requests([normal] * 3, [normal] * 3 + [high] * 2)
    latency, errors = result["findings"]
    assert latency["minutes"] == errors["minutes"] == [4, 5]
    assert errors["corroborating_signals"] == ["server_error_rate"]


@pytest.mark.parametrize("bad", [minute(request_rate=0), minute(error_rate=1.1),
                                  minute(latency_seconds=float("nan")), {}])
def test_invalid_data_is_not_healthy(bad):
    assert explain_requests([minute()] * 3, [bad] + [minute()] * 4)["status"] == "insufficient_evidence"


def test_no_baseline_no_inference():
    assert explain_requests([], [minute()] * 5)["status"] == "insufficient_evidence"


def test_client_errors_request_status_breakdown_before_assigning_a_cause():
    high = minute(error_rate=.2, client_error_rate=.2)
    result = explain_requests([minute()]*3, [high]*2 + [minute()]*3)
    finding, = result["findings"]
    assert "cannot distinguish" in finding["possible_cause"]
    assert "429" in finding["recommended_action"]
    assert "operational_signals" not in finding


def test_reduced_inputs_ignore_only_response_rate():
    before = [minute()] * 3
    a = dict(zip(BASELINE_COLUMNS, baseline_vector(before, [minute()] * 5), strict=True))
    b = dict(zip(BASELINE_COLUMNS, baseline_vector(before, [minute(response_rate=7)] * 5), strict=True))
    assert a != b
    assert len(NO_RESPONSE_COLUMNS) == 42
    assert all(a[k] == b[k] and not k.startswith("response_rate.") for k in NO_RESPONSE_COLUMNS)


def test_outside_range_does_not_call_classifier():
    bundle = {"columns": ("value",), "lower": [0], "upper": [1]}
    assert rank_vector(bundle, [2])["status"] == "outside_training_range"


def test_low_score_withholds_ranking():
    model = SimpleNamespace(classes_=["a", "b", "c"], predict_proba=lambda _: [[.4, .4, .2]])
    bundle = {"columns": ("value",), "lower": [0], "upper": [1], "model": model}
    assert rank_vector(bundle, [.5])["status"] == "inconclusive"
