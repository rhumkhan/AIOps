"""Offline rule-first diagnosis. Inputs contain no injection labels or service IDs."""

import math

from api.operational_evidence import GUIDANCE, corroborate
from api.request_evidence import _consecutive, latency_evidence
from api.request_features import MIN_SCORE
from .evaluate_diversity_lab import SIGNAL_LABEL


def accepted_signal(prediction):
    """Use only the guarded selective model's issued cause, never a raw ranking."""
    if not prediction:
        return None
    cause = prediction.get("cause")
    score = prediction.get("score")
    if (not cause or prediction.get("first") != cause or prediction.get("decision") != cause
            or prediction.get("outside_range") != [] or not isinstance(score, (int, float))
            or not MIN_SCORE <= score <= 1):
        return None
    return next((k for k, v in SIGNAL_LABEL.items() if v == cause), None)


def processing_evidence(evidence):
    """Check aligned minute readings instead of comparing unrelated peaks."""
    metrics = evidence.get("metrics", {})
    operations = evidence.get("operational_metrics", {})
    keys = ("latency_seconds", "processing_duration_seconds", "dependency_duration_seconds")
    for name, source in [(k, metrics) for k in keys] + [
            ("database_duration_seconds", operations), ("handler_cpu_seconds", operations)]:
        data = source.get(name, {})
        readings = data.get("minute_values", [])
        if len(readings) != 5 or any(not math.isfinite(x) or x < 0
                                    for x in [data.get("reference_median", -1), *readings]):
            return None
    latency, processing = metrics[keys[0]], metrics[keys[1]]
    if min(latency["reference_median"], processing["reference_median"]) <= 0:
        return None
    minutes = _consecutive([
        total >= 1.5*latency["reference_median"] and local >= 2*processing["reference_median"]
        for total, local in zip(latency["minute_values"], processing["minute_values"], strict=True)
    ])
    timing = latency_evidence(metrics, minutes)
    if timing.get("timing_signal") != keys[1]:
        return None
    finding = dict(signal="latency_seconds", minutes=timing["timing_minutes"],
                   observation="Request latency rose at least 50% and processing time at least doubled.",
                   impact_risk="If this persists, users may wait longer or encounter timeouts.", **timing)
    corroborate(finding, operations, latency, _consecutive)
    if len(finding.get("operational_signals", {})) != 1:
        return None
    return finding


def combine(evidence, prediction):
    """Prefer direct rule evidence. Require ML agreement for weaker timing evidence."""
    findings = evidence.get("findings", [])
    signals = {k for f in findings for k in f.get("operational_signals", {})}
    signal = next(iter(signals)) if len(signals) == 1 else None
    ml = accepted_signal(prediction)
    result = dict(rule=SIGNAL_LABEL.get(signal), ml=SIGNAL_LABEL.get(ml), expanded_rule=None,
                  hybrid=None, reason="insufficient_evidence", evidence=findings,
                  probable_root_cause=None, recommended_action=None, impact_risk=None)
    if evidence.get("status") not in {"observed", "no_sustained_change"}:
        return result
    if len(signals) > 1:
        result["reason"] = "ambiguous_signals"
        return result
    if signal in GUIDANCE:
        finding = next(f for f in findings if signal in f.get("operational_signals", {}))
        reason = "agreement" if ml == signal else "rule_only" if ml is None else "rule_model_conflict"
    else:
        # Do not use a timing fallback to replace any existing symptom or alternative.
        if findings:
            return result
        finding = processing_evidence(evidence)
        if not finding:
            return result
        signal = next(iter(finding["operational_signals"]))
        result.update(expanded_rule=SIGNAL_LABEL[signal], evidence=[finding])
        if ml != signal:
            result["reason"] = "timing_without_agreement"
            return result
        reason = "timing_and_model"
    cause, action = GUIDANCE[signal]
    result.update(hybrid=SIGNAL_LABEL[signal], expanded_rule=SIGNAL_LABEL[signal], reason=reason,
                  probable_root_cause=cause, recommended_action=action, impact_risk=finding.get("impact_risk"))
    return result
