import pytest

from ml.evaluate_hybrid import compare, replay
from ml.hybrid_diagnosis import combine


def prediction(cause="handler CPU work", **changes):
    row = dict(cause=cause, first=cause, decision=cause, score=.8, outside_range=[])
    row.update(changes)
    return row


def evidence():
    def series(normal, elevated):
        return dict(reference_median=normal, minute_values=[elevated]*2 + [normal]*3)
    return dict(status="no_sustained_change", findings=[], metrics={
        "latency_seconds": series(.03, .05),
        "processing_duration_seconds": series(.01, .03),
        "dependency_duration_seconds": series(.01, .01),
    }, operational_metrics={
        "handler_cpu_seconds": series(.001, .021),
        "database_duration_seconds": series(.001, .001),
    })


def test_timing_and_model_agree_without_doubling_total_latency():
    result = combine(evidence(), prediction())
    assert result["rule"] is None
    assert result["hybrid"] == result["expanded_rule"] == "handler CPU work"
    assert result["reason"] == "timing_and_model"
    assert result["evidence"][0]["operational_signals"]["handler_cpu_seconds"] == [1, 2]
    assert result["probable_root_cause"] and result["recommended_action"] and result["impact_risk"]


@pytest.mark.parametrize("model", [
    None, prediction("code error"), prediction(score=.49), prediction(score=float("nan")),
    prediction(outside_range=["cpu_share"]), prediction(decision="insufficient_evidence"),
    prediction("simulated delivery delay"), prediction(first="healthy"),
])
def test_weak_timing_needs_a_compatible_issued_choice(model):
    result = combine(evidence(), model)
    assert result["expanded_rule"] == "handler CPU work"
    assert result["hybrid"] is None and result["probable_root_cause"] is None


def test_missing_shifted_and_ambiguous_measurements_are_withheld():
    data = evidence()
    data["operational_metrics"]["handler_cpu_seconds"]["minute_values"].reverse()
    assert combine(data, prediction())["hybrid"] is None
    data = evidence()
    data["operational_metrics"]["database_duration_seconds"]["minute_values"][:2] = [.021, .021]
    assert combine(data, prediction())["hybrid"] is None
    del data["operational_metrics"]["database_duration_seconds"]
    assert combine(data, prediction())["hybrid"] is None


def test_rule_remains_available_when_ml_disagrees_or_abstains():
    data = evidence()
    data.update(status="observed", findings=[dict(impact_risk="Risk of timeouts",
                operational_signals={"database_duration_seconds": [1, 2]})])
    assert combine(data, None)["hybrid"] == "SQLite delay"
    result = combine(data, prediction())
    assert result["reason"] == "rule_model_conflict"
    assert result["hybrid"] == "SQLite delay"
    data["findings"][0]["operational_signals"]["handler_cpu_seconds"] = [1, 2]
    assert combine(data, prediction())["reason"] == "ambiguous_signals"
    assert combine(data, prediction())["hybrid"] is None


def test_no_alert_never_creates_diagnosis_and_unknown_attributions_count_as_wrong():
    row = replay(None, dict(detected_at=None, service="sample", fault_type="healthy control"), prediction())
    assert row["reason"] == "no_incident" and row["hybrid"] is None
    row.update(truth="admission delay", ml="code error")
    report = compare([row])
    assert report["ml"]["wrong"] == report["ml"]["unsupported_issued"] == 1
    assert report["hybrid"]["withheld"] == 1
