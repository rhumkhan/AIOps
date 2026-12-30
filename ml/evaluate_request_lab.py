"""Compare the local diagnosis endpoint with separately stored injection labels."""

import argparse
import hashlib
import json
import os
import uuid
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from urllib.request import urlopen

import psycopg2
from psycopg2.extras import Json, RealDictCursor

from api.request_features import EXTENDED_COLUMNS, EXTENDED_SCHEMA, MINUTES, vector
from api.run_local import local_database_url
from .request_lab_report import render

OUTPUT = Path(__file__).resolve().parents[1] / "ml" / "outputs"
MODEL = OUTPUT / "request_model" / "forest_v2.joblib"


def classify(ml, truth):
    status = ml["status"]
    if status == "not_detected":
        return "not_detected", None
    if status == "insufficient_evidence":
        return "insufficient_evidence", None
    if status in {"outside_training_range", "inconclusive"}:
        return "abstained", None
    if status != "experimental" or not ml.get("candidates"):
        raise RuntimeError(f"Cannot evaluate diagnosis in state {status}. Retry once ready.")
    prediction = ml["candidates"][0]["fault_type"]
    return ("correct" if prediction == truth else "incorrect"), prediction


def diagnose(row, *, fetch=None):
    # Only the incident ID goes to the classifier. Never send the injected cause.
    if row["incident_id"] is None:
        return {"status": "not_detected", "candidates": []}, None
    if fetch is None:
        port = int(os.getenv("AIOPS_LAB_API_PORT", "8000"))
        url = f"http://127.0.0.1:{port}/incidents/{row['incident_id']}/diagnosis"
        with urlopen(url, timeout=30) as response:
            data = json.load(response)
    else:
        data = fetch(row["incident_id"])
    incident = data["incident"]
    ml = data["ml"]
    if (incident["id"] != row["incident_id"] or incident["service"] != row["service"]
            or datetime.fromisoformat(incident["detected_at"]) != row["detected_at"]
            or ml["schema"] != EXTENDED_SCHEMA):
        raise RuntimeError("Expected the matching local incident with the eight-gauge profile")
    if ml["status"] == "collecting":
        raise RuntimeError(f"Five-minute window still collecting until {ml['ready_at']}")
    return ml, data


def save_features(cur, row, data):
    telemetry = data["telemetry"]
    summaries = telemetry["request_summaries"]
    if telemetry["complete_minutes"] != MINUTES:
        raise ValueError("Incomplete feature window")
    values = dict(zip(EXTENDED_COLUMNS, vector(summaries), strict=True))
    cur.execute(
        """INSERT INTO ml_feature_windows
           (fault_label_id, run_id, service_id, incident_id, label, feature_version, split_group_id,
            window_start, window_end, features, metric_sample_count, log_record_count)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,0)
           ON CONFLICT (fault_label_id, feature_version) DO NOTHING""",
        (row["label_id"], row["run_id"], row["service_id"], row["incident_id"], row["fault_type"],
         EXTENDED_SCHEMA, row["run_id"], data["window"]["start"], data["window"]["end_exclusive"],
         Json(values), MINUTES * len(summaries)),
    )


def observations(cur, row):
    """Show what the probes measured separately from what the model inferred."""
    # A gauge covers the preceding minute. Skip transitions between phases.
    start, end = row["start_time"], row["end_time"]
    last = (row["detected_at"] or start) + timedelta(minutes=MINUTES)
    cur.execute(
        """WITH samples AS (
            SELECT collected_at,
                   MAX(value) FILTER (WHERE name='error_rate') AS error_rate,
                   MAX(value) FILTER (WHERE name='latency_seconds') AS mean_latency,
                   MAX(value) FILTER (WHERE name='max_latency_seconds') AS max_latency
            FROM metrics
            WHERE service_id=%s AND collected_at >= %s - interval '10 seconds' AND collected_at < %s
              AND name IN ('error_rate','latency_seconds','max_latency_seconds')
            GROUP BY collected_at
        ), phases AS (
            SELECT *, CASE WHEN collected_at < %s THEN 'baseline'
                           WHEN collected_at BETWEEN %s + interval '60 seconds' AND %s THEN 'fault'
                           WHEN collected_at >= %s + interval '60 seconds' THEN 'recovery' END AS phase
            FROM samples
        )
        SELECT phase, COUNT(*) AS scrapes, MAX(error_rate) AS peak_error_fraction,
               AVG(mean_latency)*1000 AS avg_reported_latency_ms,
               MAX(max_latency)*1000 AS peak_latency_ms
        FROM phases WHERE phase IS NOT NULL GROUP BY phase ORDER BY phase""",
        (row["service_id"], start, last, start, start, end, end),
    )
    return {item["phase"]: {k: v for k, v in item.items() if k != "phase"} for item in cur.fetchall()}


def validate_injections(rows):
    # Legacy runners could label a partial injection as completed on exceptions.
    if len(rows) != 2 or len({r["service_id"] for r in rows}) != 2:
        raise RuntimeError("Expected two completed request-lab injections. Check the runner log.")
    for row in rows:
        if row["end_time"] is None:
            raise RuntimeError("Interrupted injection. Missing removal time.")
        duration = (row["end_time"] - row["start_time"]).total_seconds()
        if not 150 <= duration <= 165:
            raise RuntimeError("Interrupted injection. Exclude the whole run from evaluation.")


def max_poll_gap(start, end, timestamps):
    """Include missing polls at both edges, including a truncated recovery."""
    points = [start, *timestamps, end + timedelta(seconds=170)]
    return max((b - a).total_seconds() for a, b in zip(points, points[1:]))


def check_polling(cur, row):
    # Use the collector's own up samples. A failed check is still a poll.
    cur.execute("""SELECT collected_at FROM metrics
                   WHERE service_id=%s AND name='up' AND collected_at BETWEEN %s AND %s
                   ORDER BY collected_at""",
                (row["service_id"], row["start_time"], row["end_time"] + timedelta(seconds=170)))
    gap = max_poll_gap(row["start_time"], row["end_time"], [r["collected_at"] for r in cur.fetchall()])
    if gap > 15:
        raise RuntimeError(f"Interrupted collection for {row['service']}. Largest gap was {gap:.1f}s.")
    return gap


def evaluate(cur, run_id):
    cur.execute(
        """SELECT f.id AS label_id, f.run_id, f.service_id, s.name AS service, f.incident_id,
                  f.fault_type, i.detected_at, i.resolved_at, f.start_time, f.end_time,
                  e.outcome, e.model_output, e.prediction, e.model_sha256
           FROM fault_labels f JOIN services s ON s.id=f.service_id
           LEFT JOIN incidents i ON i.id=f.incident_id AND i.service_id=f.service_id
           LEFT JOIN ml_request_evaluations e ON e.fault_label_id=f.id
           WHERE f.scenario='controlled_request_v2' AND f.run_id=%s
           ORDER BY f.id FOR UPDATE OF f""", (run_id,),
    )
    rows = cur.fetchall()
    validate_injections(rows)
    for row in rows:
        row["max_poll_gap_seconds"] = check_polling(cur, row)
    results = []
    for row in rows:
        if not row["outcome"]:
            digest = hashlib.sha256(MODEL.read_bytes()).hexdigest()
            ml, data = diagnose(row)
            outcome, prediction = classify(ml, row["fault_type"])
            if outcome in {"correct", "incorrect", "abstained"}:
                save_features(cur, row, data)
            cur.execute(
                """INSERT INTO ml_request_evaluations
                   (fault_label_id, model_schema, model_sha256, outcome, prediction, model_output)
                   VALUES (%s,%s,%s,%s,%s,%s)""",
                (row["label_id"], EXTENDED_SCHEMA, digest, outcome, prediction, Json(ml)),
            )
            row.update(outcome=outcome, prediction=prediction, model_output=ml, model_sha256=digest)
        detected = row["detected_at"]
        resolved = row["resolved_at"]
        results.append({
            "service": row["service"], "label_id": row["label_id"], "incident_id": row["incident_id"],
            "fault_type": row["fault_type"], "prediction": row["prediction"], "outcome": row["outcome"],
            "injection_seconds": (row["end_time"] - row["start_time"]).total_seconds(),
            "max_poll_gap_seconds": row["max_poll_gap_seconds"],
            "model_output": row["model_output"], "local_model_sha256": row["model_sha256"],
            "measurements": observations(cur, row),
            "detection_seconds": (detected - row["start_time"]).total_seconds() if detected else None,
            "resolution_after_removal_seconds": (resolved - row["end_time"]).total_seconds() if resolved else None,
        })
    counts = Counter(r["outcome"] for r in results)
    ranked = counts["correct"] + counts["incorrect"]
    return {
        "run_id": run_id, "injections": len(results), "detected": len(results) - counts["not_detected"],
        "resolved": sum(r["resolution_after_removal_seconds"] is not None for r in results),
        "outcomes": dict(counts), "coverage": ranked / len(results),
        "accuracy_when_ranked": counts["correct"] / ranked if ranked else None, "results": results,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id", type=uuid.UUID)
    parser.add_argument("--compare-baseline", action="store_true",
                        help="Compare the offline baseline model without changing the API evaluation")
    parser.add_argument("--without-response", action="store_true",
                        help="Compare V2 and both baseline models, including the 42-input experiment")
    args = parser.parse_args()
    run_id = str(args.run_id)
    with closing(psycopg2.connect(local_database_url())) as db, db:
        with db.cursor(cursor_factory=RealDictCursor) as cur:
            report = evaluate(cur, run_id)
            if args.compare_baseline or args.without_response:
                from .request_baseline_lab import compare
                compare(cur, report, OUTPUT, classify, without_response=args.without_response)
        with db.cursor() as cur:
            html = render(cur, report)
    suffix = "_comparison" if args.compare_baseline else ""
    if args.without_response:
        suffix = "_ablation"
    path = OUTPUT / f"request_lab_{run_id}{suffix}.json"
    path.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    path.with_suffix(".html").write_text(html, encoding="utf-8")
    print(json.dumps(report, indent=2))
    print("Saved", path, "and", path.with_suffix(".html"))


if __name__ == "__main__":
    main()
