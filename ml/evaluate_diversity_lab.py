"""Validate a complete controlled run and materialize its diagnostic features."""

import argparse
import csv
import json
import math
from contextlib import closing
from uuid import UUID

import psycopg2
from psycopg2.extras import Json, RealDictCursor

from api.operational_evidence import GAUGES, COUNTERS
from api.request_features import EXTENDED_COLUMNS, vector
from api.run_local import local_database_url
from .evaluate_request_lab import OUTPUT, check_polling, diagnose

VERSION = "service_diagnostics_v1"
COLUMNS = (*EXTENDED_COLUMNS,
           *(k+".peak_change" for k in (*GAUGES, "processing_duration_seconds", "dependency_duration_seconds")),
           *(k+".increase" for k in COUNTERS))
SIGNAL_LABEL = {
    "database_duration_seconds": "SQLite delay",
    "handler_cpu_seconds": "handler CPU work",
    "dependency_error_rate": "upstream HTTP failure",
    "buffer_usage_ratio": "buffer quota",
    "worker_restarts_total": "worker restart",
    "handler_exceptions_total": "code error",
    "storage_write_failures_total": "SQLite storage quota",
}
EXPECTED = set(SIGNAL_LABEL.values()) | {"simulated delivery delay"}


def validate(rows):
    if (len(rows) != len(EXPECTED) or len({r["service_id"] for r in rows}) != len(EXPECTED)
            or {r["fault_type"] for r in rows} != EXPECTED
            or len({(r["run_id"], r["start_time"], r["end_time"]) for r in rows}) != 1):
        raise ValueError("Expected all eight synchronized diversity injections")
    start, end = rows[0]["start_time"], rows[0]["end_time"]
    if end is None or not 150 <= (end-start).total_seconds() <= 165:
        raise ValueError("Interrupted diversity injection")


def features(telemetry):
    evidence = telemetry.get("request_evidence", {})
    extra = evidence.get("operational_metrics", {})
    metrics = evidence.get("metrics", {})
    if (telemetry.get("complete_minutes") != 5 or telemetry.get("failed_scrapes") != 0
            or not set(GAUGES + COUNTERS) <= extra.keys()
            or not {"processing_duration_seconds", "dependency_duration_seconds"} <= metrics.keys()):
        return None
    values = dict(zip(EXTENDED_COLUMNS, vector(telemetry["request_summaries"]), strict=True))
    for key in (*GAUGES, "processing_duration_seconds", "dependency_duration_seconds"):
        data = extra[key] if key in extra else metrics[key]
        if len(data["minute_values"]) != 5:
            return None
        values[key+".peak_change"] = max(data["minute_values"]) - data["reference_median"]
    for key in COUNTERS:
        changes = extra[key]["increases"]
        if len(changes) != 4 or any(x < 0 for x in changes):
            return None
        values[key+".increase"] = sum(changes)
    return values if tuple(values) == COLUMNS and all(math.isfinite(x) for x in values.values()) else None


def export(cur, run):
    """Keep identifiers, targets and provenance outside the numeric training matrix."""
    cur.execute("""SELECT w.features, w.split_group_id, w.label, f.fault_type,
                          w.fault_label_id, w.incident_id, s.name AS service,
                          w.window_start, w.window_end
                   FROM ml_feature_windows w JOIN services s ON s.id=w.service_id
                   JOIN fault_labels f ON f.id=w.fault_label_id AND f.run_id=w.run_id
                     AND f.service_id=w.service_id AND f.incident_id=w.incident_id
                   WHERE w.run_id=%s AND w.feature_version=%s AND f.scenario='controlled_diversity_v1'
                   ORDER BY w.fault_label_id""", (run, VERSION))
    return list(cur.fetchall())


def write_dataset(rows, report, folder):
    run = report["run_id"]
    if len(rows) != report["stored"] or any(
        r["split_group_id"] != run or r["label"] != r["fault_type"]
        or set(r["features"]) != set(COLUMNS)
        or not all(math.isfinite(v) for v in r["features"].values()) for r in rows
    ):
        raise ValueError("Stored feature rows do not match this run")
    write_csv_pair(rows, folder, f"diversity_lab_{run}")


def write_csv_pair(rows, folder, base):
    with (folder/f"{base}_features.csv").open("w", encoding="utf8", newline="") as features_file, \
            (folder/f"{base}_labels.csv").open("w", encoding="utf8", newline="") as labels_file:
        inputs = csv.DictWriter(features_file, fieldnames=COLUMNS)
        inputs.writeheader()
        metadata = csv.writer(labels_file)
        keys = ("split_group_id", "fault_label_id", "incident_id", "service", "label",
                "window_start", "window_end")
        metadata.writerow(("row_index", *keys))
        for i, row in enumerate(rows):
            inputs.writerow(row["features"])
            metadata.writerow((i, *(row[key] for key in keys)))


def persist(cur, row, data, values):
    # Five polls of eight request gauges and ten operational/timing readings,
    # plus three reference polls for the seven baseline-relative inputs.
    count = 5 * (len(data["telemetry"]["request_summaries"]) + len(GAUGES) + len(COUNTERS) + 2)
    count += 3 * (len(GAUGES) + 2)
    cur.execute("""INSERT INTO ml_feature_windows
                  (fault_label_id, run_id, service_id, incident_id, label, feature_version,
                   split_group_id, window_start, window_end, features, metric_sample_count, log_record_count)
                  VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,0)
                  ON CONFLICT (fault_label_id, feature_version) DO NOTHING""",
                (row["label_id"], row["run_id"], row["service_id"], row["incident_id"],
                 row["fault_type"], VERSION, row["run_id"], data["window"]["start"],
                 data["window"]["end_exclusive"], Json(values), count))
    if not cur.rowcount:
        cur.execute("""SELECT features, split_group_id FROM ml_feature_windows
                       WHERE fault_label_id=%s AND feature_version=%s""", (row["label_id"], VERSION))
        stored = cur.fetchone()
        if stored["features"] != values or stored["split_group_id"] != row["run_id"]:
            raise ValueError("Stored vector changed. Review the feature version before rebuilding.")


def evaluate(cur, run, *, fetch=None):
    cur.execute("""SELECT f.id AS label_id, f.run_id, f.service_id, s.name AS service,
                          f.incident_id, f.fault_type, f.start_time, f.end_time,
                          i.detected_at, i.resolved_at
                   FROM fault_labels f JOIN services s ON s.id=f.service_id
                   LEFT JOIN incidents i ON i.id=f.incident_id AND i.service_id=f.service_id
                   WHERE f.scenario='controlled_diversity_v1' AND f.run_id=%s
                   ORDER BY f.id FOR UPDATE OF f""", (run,))
    rows = cur.fetchall()
    validate(rows)
    results = []
    for row in rows:
        gap = check_polling(cur, row)
        ml, data = diagnose(row, fetch=fetch)
        telemetry = data["telemetry"] if data else {}
        findings = telemetry.get("request_evidence", {}).get("findings", [])
        signals = sorted({key for finding in findings for key in finding.get("operational_signals", {})})
        prediction = SIGNAL_LABEL.get(signals[0]) if len(signals) == 1 else None
        values = features(telemetry)
        if values is not None:
            persist(cur, row, data, values)
        detected, resolved = row["detected_at"], row["resolved_at"]
        results.append(dict(service=row["service"], label_id=row["label_id"], truth=row["fault_type"],
                            incident=row["incident_id"], rule_hypothesis=prediction,
                            match=prediction == row["fault_type"], findings=findings,
                            model=ml, max_gap_seconds=gap, stored_inputs=len(values or {}),
                            detection_seconds=(detected-row["start_time"]).total_seconds() if detected else None,
                            resolution_seconds=(resolved-row["end_time"]).total_seconds() if resolved else None))
    return dict(run_id=run, feature_version=VERSION, results=results,
                detected=sum(r["incident"] is not None for r in results),
                resolved=sum(r["resolution_seconds"] is not None for r in results),
                stored=sum(bool(r["stored_inputs"]) for r in results),
                rule_matches=sum(r["match"] for r in results),
                withheld=sum(r["incident"] is not None and r["rule_hypothesis"] is None for r in results))


def evaluate_run(run, *, fetch=None):
    with closing(psycopg2.connect(local_database_url())) as db, db:
        with db.cursor(cursor_factory=RealDictCursor) as cur:
            report = evaluate(cur, run, fetch=fetch)
            rows = export(cur, run)
    write_dataset(rows, report, OUTPUT)
    path = OUTPUT / f"diversity_lab_{run}.json"
    path.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf8")
    return report, rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id", type=UUID)
    run = str(parser.parse_args().run_id)
    report, _ = evaluate_run(run)
    print({k: v for k, v in report.items() if k != "results"})
    for r in report["results"]:
        print(r["incident"], r["truth"], r["rule_hypothesis"], r["stored_inputs"], r["model"]["status"])
    print("Saved", OUTPUT / f"diversity_lab_{run}.json")


if __name__ == "__main__":
    main()
