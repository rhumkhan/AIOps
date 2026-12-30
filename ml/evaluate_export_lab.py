"""Prospective offline comparison of frozen policies on the CSV workload."""

import argparse
import json
from contextlib import closing
from datetime import timedelta
from uuid import UUID

import joblib
import psycopg2
from psycopg2.extras import RealDictCursor

from api.run_local import local_database_url
from scenarios.export_manifest import BUNDLE, ROOT, verify
from .evaluate_hybrid import compare, replay, rows_for
from .evaluate_request_lab import check_polling
from .train_selective_diagnosis import COLUMNS, HEALTHY, OUTPUT, SCHEMA, SUPPORTED, UNKNOWN, decide, extract

CONTROL = "healthy control"
UNFAMILIAR = {"capacity rejection", "encoder lock wait"}
CASES = {CONTROL, "code error", "SQLite delay", "handler CPU work"} | UNFAMILIAR


def validate(run, rows, bundle):
    if (not bundle["offline_only"] or bundle["schema"] != SCHEMA or tuple(bundle["columns"]) != COLUMNS
            or set(bundle["model"].classes_) != SUPPORTED | {HEALTHY, UNKNOWN}
            or not bundle["runs"] or run in bundle["runs"]):
        raise ValueError("Expected the frozen selective forest excluding the export run")
    if (len(rows) != len(CASES) or {r["fault_type"] for r in rows} != CASES
            or {r["service"] for r in rows} != {f"export-lab-{i}" for i in range(1, 7)}
            or {r["run_id"] for r in rows} != {run}
            or len({(r["start_time"], r["end_time"]) for r in rows}) != 1):
        raise ValueError("Expected all six synchronized export cases")
    start, end = rows[0]["start_time"], rows[0]["end_time"]
    if not end or not 150 <= (end-start).total_seconds() <= 165:
        raise ValueError("Interrupted export run")


def evaluate(cur, run, bundle):
    rows = rows_for(cur, [run], "controlled_export_v1")
    validate(run, rows, bundle)
    results = []
    for row in rows:
        gap = check_polling(cur, row)
        cur.execute("""SELECT id, resolved_at FROM incidents
                       WHERE service_id=%s AND detected_at BETWEEN %s AND %s ORDER BY id""",
                    (row["service_id"], row["start_time"], row["end_time"]+timedelta(seconds=170)))
        alerts = {r["id"]: r["resolved_at"] for r in cur.fetchall()}
        start = row["detected_at"]
        end = alerts[row["incident_id"]] if start else None
        # Use an incident anchor, including for the reference period. The actual
        # injection time is reserved for detection metrics and the control.
        window = dict(row, start_time=start or row["start_time"])
        _, x = extract(cur, window)
        prediction = decide(bundle, x)
        result = replay(cur, row, prediction)
        result.update(ml_details=prediction, shadow_only=start is None, alerts=list(alerts),
                      max_gap_seconds=gap, resolved=end is not None,
                      detection_seconds=(start-row["start_time"]).total_seconds() if start else None,
                      recovery_seconds=(end-row["end_time"]).total_seconds() if end else None)
        results.append(result)
    return summarize(results)


def summarize(results):
    control = next(r for r in results if r["truth"] == CONTROL)
    faults = [r for r in results if r["truth"] != CONTROL]
    detected = [r for r in faults if r["incident"] is not None]
    return dict(healthy_alerts=len(control["alerts"]), fault_count=len(faults), detected=len(detected),
                resolved=sum(r["resolved"] for r in detected),
                missed=[r["truth"] for r in faults if r["incident"] is None],
                methods_on_detected=compare(detected),
                unfamiliar_in_range=[r["truth"] for r in detected
                                     if r["truth"] in UNFAMILIAR and not r["ml_details"]["outside_range"]],
                results=results)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id", type=UUID)
    run = str(parser.parse_args().run_id)
    hashes = verify(run)
    bundle = joblib.load(ROOT / BUNDLE)
    with closing(psycopg2.connect(local_database_url())) as db:
        db.set_session(readonly=True, isolation_level="REPEATABLE READ")
        with db.cursor(cursor_factory=RealDictCursor) as cur:
            report = evaluate(cur, run, bundle)
    path = OUTPUT / f"export_lab_{run}.json"
    path.write_text(json.dumps(dict(run=run, versions=hashes, **report), indent=2, allow_nan=False),
                    encoding="utf8")
    print({k: v for k, v in report.items() if k != "results"})
    for case in report["results"]:
        print(case["incident"], case["truth"], case["reason"], case["hybrid"])
    print("Saved", path)


if __name__ == "__main__":
    main()
