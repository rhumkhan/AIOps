"""Evaluate frozen local forests on the held-out search service. No fitting."""

import argparse
import hashlib
import json
import os
from contextlib import closing
from datetime import timedelta
from uuid import UUID

import joblib
import numpy as np
import psycopg2
from fastapi.encoders import jsonable_encoder
from psycopg2.extras import RealDictCursor

from api.diagnosis import diagnosis, profile_for, read_window
from api.request_features import MIN_SCORE, outside_range
from api.run_local import local_database_url
from .evaluate_diversity_lab import EXPECTED, OUTPUT, SIGNAL_LABEL, VERSION, features
from .evaluate_request_lab import check_polling, diagnose
from .train_diversity_model import PROFILES

CONTROL = "healthy control"
UNKNOWN = {"rate limiting", "admission delay"}
CASES = UNKNOWN | {CONTROL, "code error", "SQLite delay"}


def load_frozen(run):
    models, digests = {}, {}
    for profile in ("full", "operational"):
        path = OUTPUT / f"diversity_batch_rotation_v1_offline_{profile}_forest.joblib"
        digests[profile] = hashlib.sha256(path.read_bytes()).hexdigest()
        model = joblib.load(path)
        if (not model["offline_only"] or model["schema"] != VERSION or model["profile"] != profile
                or tuple(model["columns"]) != PROFILES[profile] or set(model["model"].classes_) != EXPECTED
                or not model["runs"] or run in model["runs"]):
            raise ValueError("Expected a compatible offline model excluding this test run")
        models[profile] = model
    if models["full"]["runs"] != models["operational"]["runs"]:
        raise ValueError("The models must share the same training runs")
    return models, digests


def rank(bundle, values):
    if values is None:
        return {"status": "missing_inputs", "issued": None}
    columns = bundle["columns"]
    x = [values[k] for k in columns]
    if not np.isfinite(x).all():
        raise ValueError("Non-finite model input")
    flags = outside_range(x, bundle["lower"], bundle["upper"], columns)
    model = bundle["model"]
    scores = model.predict_proba([x])[0]
    first, score = str(model.classes_[scores.argmax()]), float(scores.max())
    status = "outside_training_range" if flags else "inconclusive" if score < MIN_SCORE else "issued"
    return dict(status=status, first=first, score=score, outside_range=flags,
                issued=first if status == "issued" else None)


def score(telemetry, models):
    evidence = telemetry.get("request_evidence", {})
    findings = evidence.get("findings", [])
    signals = {key for finding in findings for key in finding.get("operational_signals", {})}
    rule = SIGNAL_LABEL.get(next(iter(signals))) if len(signals) == 1 else None
    values = features(telemetry)
    predictions = {key: rank(model, values) for key, model in models.items()}
    for prediction in predictions.values():
        # Test an additional policy separately. A class inferred by elimination
        # (e.g. delivery delay) is not an independently measured cause.
        prediction["corroborated"] = rule if rule == prediction["issued"] else None
    return dict(findings=findings, rule=rule, models=predictions,
                input_count=len(values or {}), evidence_status=evidence.get("status"))


def validate(rows):
    if (len(rows) != len(CASES) or {r["fault_type"] for r in rows} != CASES
            or len({r["service_id"] for r in rows}) != len(CASES)
            or len({(r["start_time"], r["end_time"], r["run_id"]) for r in rows}) != 1):
        raise ValueError("Expected a complete synchronized five-service search experiment")
    start, end = rows[0]["start_time"], rows[0]["end_time"]
    if not end or not 150 <= (end-start).total_seconds() <= 165:
        raise ValueError("Incomplete injection")


def summarize(results, get_prediction):
    # Never credit a counterfactual prediction on a missed incident.
    detected = [r for r in results if r["incident"] is not None]
    known = [r for r in detected if r["truth"] in EXPECTED]
    unknown = [r for r in detected if r["truth"] in UNKNOWN]
    return dict(known_correct=sum(get_prediction(r) == r["truth"] for r in known),
                known_wrong=sum(get_prediction(r) not in (None, r["truth"]) for r in known),
                known_withheld=sum(get_prediction(r) is None for r in known),
                known_missed=sum(r["incident"] is None and r["truth"] in EXPECTED for r in results),
                unknown_false_attributions=sum(get_prediction(r) is not None for r in unknown),
                unknown_withheld=sum(get_prediction(r) is None for r in unknown),
                unknown_missed=sum(r["incident"] is None and r["truth"] in UNKNOWN for r in results))


def local_diagnosis(incident_id):
    return jsonable_encoder(diagnosis(incident_id))


def evaluate(cur, run, models):
    cur.execute("""SELECT f.run_id, f.service_id, s.name AS service, f.fault_type, f.incident_id,
                          f.start_time, f.end_time, i.detected_at, i.resolved_at
                   FROM fault_labels f JOIN services s ON s.id=f.service_id
                   LEFT JOIN incidents i ON i.id=f.incident_id AND i.service_id=f.service_id
                   WHERE f.run_id=%s AND f.scenario='controlled_search_v1' ORDER BY f.id""", (run,))
    rows = cur.fetchall()
    validate(rows)
    results = []
    for row in rows:
        gap = check_polling(cur, row)
        cur.execute("""SELECT id FROM incidents WHERE service_id=%s AND detected_at BETWEEN %s AND %s
                       ORDER BY id""", (row["service_id"], row["start_time"],
                                        row["end_time"]+timedelta(seconds=170)))
        incident_ids = [item["id"] for item in cur.fetchall()]
        ml, data = diagnose(row, fetch=local_diagnosis)
        if data is not None:
            telemetry = data["telemetry"]
        else:
            # A fixed shadow window tests the models on healthy or missed
            # traffic without creating an incident or a live recommendation.
            mapping, timings = profile_for(row["service"])
            start = row["start_time"]
            telemetry, _, _ = read_window(cur, row["service_id"], start, start+timedelta(minutes=5),
                                          mapping, compare_reference=True, timings=timings)
        result = score(telemetry, models)
        if not result["input_count"]:
            raise ValueError(f"Incomplete diagnostic features for {row['service']}")
        detected, resolved = row["detected_at"], row["resolved_at"]
        result.update(service=row["service"], truth=row["fault_type"], incident=row["incident_id"],
                      all_incidents=incident_ids, shadow_only=data is None, max_gap_seconds=gap,
                      detection_seconds=(detected-row["start_time"]).total_seconds() if detected else None,
                      recovery_seconds=(resolved-row["end_time"]).total_seconds() if resolved else None,
                      resolved=resolved is not None, live_status=ml["status"],
                      live_first=ml["candidates"][0]["fault_type"] if ml.get("candidates") else None)
        results.append(result)
    faults = [r for r in results if r["truth"] != CONTROL]
    control = next(r for r in results if r["truth"] == CONTROL)
    outcomes = {"rules": summarize(faults, lambda r: r["rule"])}
    for profile in models:
        for key in ("issued", "corroborated"):
            outcomes[f"{profile}_{key}"] = summarize(
                faults, lambda r, p=profile, k=key: r["models"][p][k])
    return dict(run_id=run, fault_cases=len(faults), detected=sum(r["incident"] is not None for r in faults),
                resolved=sum(r["resolved"] for r in faults), healthy_alerts=len(control["all_incidents"]),
                outcomes=outcomes, results=results)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id", type=UUID)
    run = str(parser.parse_args().run_id)
    models, digests = load_frozen(run)
    os.environ["DATABASE_URL"] = local_database_url()
    with closing(psycopg2.connect(os.environ["DATABASE_URL"])) as db:
        db.set_session(readonly=True)
        with db.cursor(cursor_factory=RealDictCursor) as cur:
            report = evaluate(cur, run, models)
    report["model_sha256"] = digests
    path = OUTPUT / f"search_lab_{run}.json"
    path.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf8")
    print("Detected", report["detected"], "Resolved", report["resolved"], "Healthy alerts", report["healthy_alerts"])
    for r in report["results"]:
        print(r["truth"], r["incident"], r["rule"], {k: p["issued"] for k, p in r["models"].items()})
    print("Saved", path)


if __name__ == "__main__":
    main()
