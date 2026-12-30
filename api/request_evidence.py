"""Describe sustained request symptoms independently of ML and fault labels."""

from statistics import median
from math import isclose, isfinite

if __package__:
    from .request_features import BASELINE_MINUTES, MINUTES
    from .operational_evidence import corroborate, summarize_operations
else:
    from request_features import BASELINE_MINUTES, MINUTES
    from operational_evidence import corroborate, summarize_operations


def _consecutive(flags):
    return [i + 1 for i, hit in enumerate(flags)
            if hit and ((i and flags[i - 1]) or (i + 1 < len(flags) and flags[i + 1]))]


def _increased(value, reference):
    delta = value - reference
    return delta >= 0.01 or isclose(delta, 0.01, rel_tol=0.0, abs_tol=1e-12)


TIMINGS = ("processing_duration_seconds", "dependency_duration_seconds")


def latency_evidence(metrics, slow):
    """Localize a sustained change only when one serial segment dominates it."""
    if not all(key in metrics for key in TIMINGS):
        return {}
    latency = metrics["latency_seconds"]
    supported = {}
    for key, other in (TIMINGS, TIMINGS[::-1]):
        hits = []
        for i, observed in enumerate(latency["minute_values"]):
            extra = observed - latency["reference_median"]
            a, b = (metrics[k]["minute_values"][i] for k in (key, other))
            delta = a - metrics[key]["reference_median"]
            other_delta = b - metrics[other]["reference_median"]
            hits.append(i+1 in slow and a+b <= observed * 1.05 and delta >= .6*extra
                        and delta >= 2*max(0, other_delta))
        minutes = _consecutive(hits)
        if minutes:
            supported[key] = minutes
    if len(supported) != 1:
        return {}
    key, minutes = next(iter(supported.items()))
    service = key == TIMINGS[0]
    return {
        "timing_signal": key, "timing_minutes": minutes,
        "possible_cause": ("Most added latency appears in service processing."
                           if service else "Most added latency appears while waiting for a dependency."),
        "recommended_action": ("Compare handler spans and queue times with recent deployment changes."
                               if service else "Check downstream spans, dependency health and connection waits."),
    }


def explain_requests(before, during):
    """Compare selected minute readings and report only supported hypotheses."""
    if len(before) != BASELINE_MINUTES or len(during) != MINUTES:
        return {"status": "insufficient_evidence", "reason": "Incomplete request history."}
    for row in [*before, *during]:
        if any(key not in row for key in ("request_rate", "error_rate", "latency_seconds")):
            return {"status": "insufficient_evidence", "reason": "Missing required measurement."}
        if any(not isfinite(value) or value < 0 or (key.endswith("error_rate") and value > 1)
               for key, value in row.items()):
            return {"status": "insufficient_evidence", "reason": "Invalid request measurement."}
    if any(r["request_rate"] <= 0 for r in [*before, *during]):
        return {"status": "insufficient_evidence", "reason": "No traffic in one or more minutes."}
    usable_timings = all(all(k in r for k in TIMINGS)
                         and sum(r[k] for k in TIMINGS) <= 1.05*r["latency_seconds"]
                         for r in [*before, *during])
    findings = []
    metrics = {}
    for key in ("latency_seconds", "error_rate", "server_error_rate", "client_error_rate", *TIMINGS):
        if key in TIMINGS and not usable_timings:
            continue
        if not all(key in row for row in [*before, *during]):
            continue
        reference = median(row[key] for row in before)
        values = [row[key] for row in during]
        metrics[key] = {"reference_median": reference, "minute_values": values}

    latency = metrics["latency_seconds"]
    normal = latency["reference_median"]
    if normal > 0:
        slow = _consecutive([x >= 2 * normal for x in latency["minute_values"]])
        if slow:
            findings.append({
                "signal": "latency_seconds", "minutes": slow,
                "observation": "Mean request latency reached at least twice the reference median.",
                "possible_cause": "Extra time in the service, a dependency or the network path.",
                "impact_risk": "If this persists, users may wait longer or encounter timeouts.",
                "recommended_action": "Compare server processing time with end-to-end latency. "
                                      "Inspect slow dependency spans for the affected routes.",
            })
            findings[-1].update(latency_evidence(metrics, slow))

    errors = metrics["error_rate"]
    elevated = _consecutive([_increased(v, errors["reference_median"]) for v in errors["minute_values"]])
    if elevated:
        matching = []
        for key in ("server_error_rate", "client_error_rate"):
            if key in metrics:
                group = metrics[key]
                hits = _consecutive([i in elevated and _increased(v, group["reference_median"])
                                     for i, v in enumerate(group["minute_values"], 1)])
                if hits:
                    matching.append(key)
        cause, action = (
            "The failure source is unclear from the overall error rate.",
            "Group failures by route and response status, then inspect the corresponding logs.",
        )
        if matching == ["server_error_rate"]:
            cause = "The service or an upstream dependency may be returning server errors."
            action = "Inspect error logs and dependency responses for the affected routes and times."
        elif matching == ["client_error_rate"]:
            cause = ("More requests returned 4xx responses. The aggregate rate cannot distinguish "
                     "rate limiting, access restrictions or invalid requests.")
            action = ("Group 4xx responses by status code and route. Check rate limits for 429, "
                      "credentials and permissions for 401 or 403, and request formats for 400 or 422.")
        findings.append({
            "signal": "error_rate", "minutes": elevated, "corroborating_signals": matching,
            "observation": "The failed request fraction rose at least one percentage point above its reference.",
            "possible_cause": cause,
            "impact_risk": "If this persists, some requests may fail and users may need to retry.",
            "recommended_action": action,
        })

    operations = summarize_operations(before, during)
    for finding in findings:
        corroborate(finding, operations, latency, _consecutive)
    return {"status": "observed" if findings else "no_sustained_change",
            "operational_metrics": operations,
            "method": "two_consecutive_minutes_v1", "metrics": metrics, "findings": findings}
