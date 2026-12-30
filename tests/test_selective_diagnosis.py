import numpy as np
import pytest

from api.operational_evidence import COUNTERS, GAUGES
from api.request_features import EXTENDED_METRICS
from ml.train_selective_diagnosis import (COLUMNS, HEALTHY, UNKNOWN, UNSUPPORTED,
                                         decide, fit, summarize, vector)


def sample(**changes):
    row = dict.fromkeys((*EXTENDED_METRICS, *COUNTERS, *GAUGES), 0.)
    row.update(request_rate=2., response_rate=2., latency_seconds=.02, max_latency_seconds=.05)
    row.update(changes)
    return row


def test_change_requires_both_minutes_and_ignores_identifiers():
    normal = sample()
    error = sample(error_rate=.2, server_error_rate=.2, label="private", service="ignored")
    assert not vector(normal, [normal, error]).any()
    values = dict(zip(COLUMNS, vector(normal, [error, error]), strict=True))
    assert values["error_change"] == .2
    assert "label" not in values and "service" not in values


def test_counter_reset_and_missing_measurement_are_not_healthy():
    with pytest.raises(ValueError, match="reset"):
        vector(sample(), [sample(handler_exceptions_total=2), sample()])
    with pytest.raises(ValueError, match="Missing"):
        vector(sample(), [sample(), {}])
    with pytest.raises(ValueError, match="No traffic"):
        vector(sample(), [sample(), sample(request_rate=0)])


def test_guard_minute_does_not_inflate_observed_counter_rate():
    before = sample(handler_exceptions_total=10)
    observations = [sample(handler_exceptions_total=n) for n in (11, 17)]
    values = vector(sample(), observations, counter_start=before)
    assert values[COLUMNS.index("handler_exceptions_total.per_request")] == pytest.approx(1/120)


def test_training_excludes_both_windows_of_held_out_pairs():
    pairs = np.zeros((3, 2, len(COLUMNS)))
    pairs[0, 1, 0] = .5
    pairs[1, 1, 1] = .1
    pairs[2] = 99
    model = fit(pairs, [UNSUPPORTED, "code error", "SQLite delay"], [0, 1])
    assert set(model["model"].classes_) == {HEALTHY, UNKNOWN, "code error"}
    assert model["upper"].max() == .5
    assert decide(model, pairs[2, 0])["decision"] == UNKNOWN
    assert decide(model, pairs[2, 1])["cause"] is None


def test_false_healthy_is_distinct_from_abstention():
    healthy = dict(decision=HEALTHY, cause=None, outside_range=[])
    unknown = dict(decision=UNKNOWN, cause=None)
    cases = [dict(truth="code error", control=healthy, incident=healthy, excluded_class=healthy),
             dict(truth=UNSUPPORTED, control=healthy, incident=unknown)]
    summary = summarize(cases)
    assert summary["known_as_healthy"] == summary["excluded_as_healthy"] == 1
    assert summary["excluded_withheld"] == 0
    assert summary["unsupported_withheld"] == 1
