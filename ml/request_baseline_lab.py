"""Offline baseline model evaluation on independently labelled lab runs."""

from collections import Counter
from datetime import timedelta
from hashlib import sha256
from io import BytesIO
from statistics import median

import joblib
import sklearn

from api import request_features as features
from api.diagnosis import mapping_for, rank_vector, reference_minutes, request_minutes
from api.request_evidence import explain_requests


def load_candidate(path, schema=features.BASELINE_SCHEMA, columns=features.BASELINE_COLUMNS):
    raw = path.read_bytes()
    bundle = joblib.load(BytesIO(raw))
    if (bundle["schema"] != schema or bundle["columns"] != columns
            or bundle["sklearn"] != sklearn.__version__
            or bundle["reference_minutes"] != features.BASELINE_MINUTES
            or bundle["gap_minutes"] != features.GUARD_MINUTES
            or bundle["minutes"] != features.MINUTES
            or bundle["model"].n_features_in_ != len(columns)):
        raise ValueError("Rebuild the local research model with ml.compare_request_baseline")
    return bundle, sha256(raw).hexdigest()


def score_incident(cur, incident_id, bundle):
    """Only incident time, registered gauges and their quality enter this evaluation."""
    if incident_id is None:
        return {"status": "not_detected"}, {}
    cur.execute(
        """SELECT i.service_id, s.name, i.detected_at, NOW() AS as_of
           FROM incidents i JOIN services s ON i.service_id=s.id WHERE i.id=%s""", (incident_id,))
    row = cur.fetchone()
    sid, start = row["service_id"], row["detected_at"]
    end = start + timedelta(minutes=features.MINUTES)
    if row["as_of"] < end:
        raise RuntimeError(f"Wait until the full window is available at {end}")
    ref_end = start - timedelta(minutes=features.GUARD_MINUTES)
    ref_start = ref_end - timedelta(minutes=features.BASELINE_MINUTES)
    names = mapping_for(row["name"])
    if not names or features.schema_for(names) != features.EXTENDED_SCHEMA:
        raise ValueError("Expected a reviewed eight-gauge service mapping")
    labels = {}
    before, problems = reference_minutes(cur, sid, start, names, labels)
    during, _, current_problems = request_minutes(cur, sid, start, end, names, features.MINUTES, labels=labels)
    if problems or current_problems:
        return {"status": "insufficient_evidence", "reference": problems, "incident": current_problems}, {}
    try:
        values = features.baseline_vector(before, during)
    except ValueError as exc:
        return {"status": "insufficient_evidence", "reason": str(exc)}, {}
    details = {
        "reference_start": ref_start.isoformat(), "reference_end_exclusive": ref_end.isoformat(),
        "incident_start": start.isoformat(), "incident_end_exclusive": end.isoformat(),
        "reference": before, "incident": during,
        "normal_latency_ms": 1000 * median(r["latency_seconds"] for r in before),
        "normal_error_rate": median(r["error_rate"] for r in before),
        "features": dict(zip(features.BASELINE_COLUMNS, values, strict=True)),
    }
    return score_features(bundle, details)


def score_features(bundle, details):
    values = [details["features"][name] for name in bundle["columns"]]
    decision = rank_vector(bundle, values)
    if decision["status"] == "outside_training_range":
        details["outside_bounds"] = {
            name: {"value": value, "min": float(lo), "max": float(hi)}
            for name, value, lo, hi in zip(bundle["columns"], values,
                                            bundle["lower"], bundle["upper"], strict=True)
            if name in decision["features"]
        }
    return decision, details


def compare(cur, report, output, classify, *, without_response=False):
    bundle, digest = load_candidate(output / "request_baseline_offline.joblib")
    if without_response:
        reduced, reduced_digest = load_candidate(output / "request_no_response_offline.joblib",
                                                features.NO_RESPONSE_SCHEMA, features.NO_RESPONSE_COLUMNS)
        if reduced["groundtruth_sha256"] != bundle["groundtruth_sha256"]:
            raise ValueError("Research models were trained on different ground truth")
        reduced_counts = Counter()
    counts = Counter()
    for result in report["results"]:
        ml, details = score_incident(cur, result["incident_id"], bundle)
        # Labels are used only after scoring, never to define the window.
        outcome, prediction = classify(ml, result["fault_type"])
        counts[outcome] += 1
        result["baseline"] = {"outcome": outcome, "prediction": prediction, "model_output": ml, **details}
        if "features" in details:
            result["request_evidence"] = explain_requests(details["reference"], details["incident"])
        elif ml["status"] == "insufficient_evidence":
            reasons = [*ml.get("reference", []), *ml.get("incident", [])]
            if ml.get("reason"):
                reasons.append(ml["reason"])
            result["request_evidence"] = {"status": "insufficient_evidence", "reasons": reasons}
        if without_response:
            if "features" in details:
                inputs = {k: details["features"][k] for k in reduced["columns"]}
                decision, extra = score_features(reduced, {"features": inputs})
            else:
                decision, extra = ml, {}
            outcome, prediction = classify(decision, result["fault_type"])
            reduced_counts[outcome] += 1
            result["without_response"] = {"outcome": outcome, "prediction": prediction,
                                           "model_output": decision, **extra}

    def summary(model, checksum, totals):
        ranked = totals["correct"] + totals["incorrect"]
        return {"model_sha256": checksum, "schema": model["schema"], "outcomes": dict(totals),
                "coverage": ranked / len(report["results"]),
                "accuracy_when_ranked": totals["correct"] / ranked if ranked else None}

    report["baseline"] = summary(bundle, digest, counts)
    if without_response:
        report["without_response"] = summary(reduced, reduced_digest, reduced_counts)
