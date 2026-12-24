"""Hold out the quote application. Evaluate timing rules separately from ML."""

import argparse
import json
from contextlib import closing
from uuid import UUID

import psycopg2
from psycopg2.extras import RealDictCursor

from api.diagnosis import check_timing_conflict, rank_vector
from api.request_features import EXTENDED_COLUMNS, vector
from api.run_local import local_database_url
from .compare_multisource import OUT, classifiers, training_data
from .evaluate_request_lab import check_polling, diagnose, validate_injections

CAUSES = {"processing_duration_seconds": "processing delay",
          "dependency_duration_seconds": "dependency delay"}


def mixed_model(run_id):
    x, y, _, _, benchmark_size, digest, runs, _ = training_data()
    if run_id in runs or set(y) & set(CAUSES.values()):
        raise ValueError("Expected a held-out run with previously unseen fault classes")
    bundle = dict(columns=EXTENDED_COLUMNS, lower=x.min(axis=0), upper=x.max(axis=0),
                  model=classifiers()["forest"].fit(x, y))
    return bundle, dict(benchmark_size=benchmark_size, benchmark_digest=digest,
                        local_size=len(y)-benchmark_size, training_runs=runs)


def check_case(cur, row, bundle):
    gap = check_polling(cur, row)
    decision, data = diagnose(row)
    telemetry = data["telemetry"] if data else {}
    evidence = telemetry.get("request_evidence", {})
    signal = next((f for f in evidence.get("findings", []) if f["signal"] == "latency_seconds"), {})
    probable = CAUSES.get(signal.get("timing_signal"))
    summaries = telemetry.get("request_summaries")
    mixed = (rank_vector(bundle, vector(summaries)) if summaries else
             {"status": "insufficient_evidence" if data else "not_detected"})
    start, end = row["start_time"], row["end_time"]
    detected, resolved = row["detected_at"], row["resolved_at"]
    cur.execute("""SELECT count(*) AS alerts FROM incidents
                   WHERE service_id=%s AND detected_at >= %s - interval '270 seconds'
                   AND detected_at < %s""", (row["service_id"], start, start))
    return dict(service=row["service"], incident=row["incident_id"], truth=row["fault_type"],
                max_poll_gap_seconds=gap, additional_alerts_before_injection=cur.fetchone()["alerts"],
                detection_seconds=(detected-start).total_seconds() if detected else None,
                resolution_after_removal_seconds=(resolved-end).total_seconds() if resolved else None,
                rule_prediction=probable, rule_match=probable == row["fault_type"],
                evidence=evidence, api_model=decision, mixed_model=mixed,
                mixed_after_timing_check=check_timing_conflict(mixed, evidence))


def evaluate(run_id):
    bundle, training = mixed_model(run_id)
    with closing(psycopg2.connect(local_database_url())) as db:
        db.set_session(readonly=True, isolation_level="REPEATABLE READ")
        with db.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""SELECT f.service_id, s.name AS service, f.fault_type, f.start_time,
                                  f.end_time, f.incident_id, i.detected_at, i.resolved_at
                           FROM fault_labels f JOIN services s ON s.id=f.service_id
                           LEFT JOIN incidents i ON i.id=f.incident_id AND i.service_id=f.service_id
                           WHERE f.run_id=%s AND f.scenario='controlled_quote_v1'
                           ORDER BY f.id""", (run_id,))
            rows = cur.fetchall()
            validate_injections(rows)
            if {r["fault_type"] for r in rows} != set(CAUSES.values()):
                raise ValueError("Expected one injection of each quote fault")
            cases = [check_case(cur, row, bundle) for row in rows]
    return dict(run_id=run_id, training=training, results=cases,
                rule_matches=sum(r["rule_match"] for r in cases),
                ml_limit="Neither injected class is in the training vocabulary. ML outputs are exploratory.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id", type=UUID)
    args = parser.parse_args()
    report = evaluate(str(args.run_id))
    path = OUT / f"quote_lab_{args.run_id}.json"
    path.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf8")
    for case in report["results"]:
        print(case["service"], "rule", case["rule_prediction"], "label", case["truth"],
              "V2", case["api_model"]["status"], "mixed", case["mixed_model"]["status"])
    print("Saved", path)


if __name__ == "__main__":
    main()
