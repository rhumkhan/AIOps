"""Replay saved out-of-fold ML choices against the matching PostgreSQL telemetry."""

import json
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta

import psycopg2
from psycopg2.extras import RealDictCursor

from api.diagnosis import profile_for, read_window
from api.run_local import local_database_url
from .evaluate_search_lab import CONTROL, validate as validate_search
from .hybrid_diagnosis import combine
from .train_diversity_model import OUTPUT, audit
from .train_selective_diagnosis import SCHEMA, SUPPORTED


def compare(rows):
    results = {}
    for method in ("rule", "ml", "expanded_rule", "hybrid"):
        issued = [r for r in rows if r[method] is not None]
        correct = sum(r[method] == r["truth"] for r in issued)
        results[method] = dict(correct=correct, wrong=len(issued)-correct,
                               withheld=len(rows)-len(issued),
                               unsupported_issued=sum(r["truth"] not in SUPPORTED for r in issued))
    return results


def replay(cur, row, prediction):
    start = row["detected_at"]
    if start is None:
        return dict(incident=None, service=row["service"], truth=row["fault_type"], reason="no_incident",
                    rule=None, expanded_rule=None, ml=None, hybrid=None)
    mapping, timings = profile_for(row["service"])
    telemetry, _, problems = read_window(cur, row["service_id"], start, start+timedelta(minutes=5),
                                         mapping, compare_reference=True, timings=timings)
    evidence = telemetry.get("request_evidence", {})
    if problems or telemetry["failed_scrapes"] or evidence.get("status") not in {"observed", "no_sustained_change"}:
        raise ValueError(f"Incomplete telemetry for incident {row['incident_id']}")
    result = combine(evidence, prediction)
    return dict(incident=row["incident_id"], service=row["service"], truth=row["fault_type"],
                run=row["run_id"], **result)


def rows_for(cur, runs, scenario):
    cur.execute("""SELECT f.id, f.run_id, f.service_id, s.name AS service, f.fault_type,
                          f.start_time, f.end_time, f.incident_id, i.detected_at
                   FROM fault_labels f JOIN services s ON s.id=f.service_id
                   LEFT JOIN incidents i ON i.id=f.incident_id AND i.service_id=f.service_id
                   WHERE f.scenario=%s AND f.run_id=ANY(%s) ORDER BY f.id""", (scenario, runs))
    rows = cur.fetchall()
    if any(r["incident_id"] is not None and r["detected_at"] is None for r in rows):
        raise ValueError("Incident and service IDs disagree")
    return rows


def evaluate(cur, report):
    _, labels, baseline = audit(OUTPUT, "diversity_batch_rotation_v1")
    if report["schema"] != SCHEMA or len(report["cases"]) != len(labels):
        raise ValueError("Incompatible selective model report")
    runs = sorted({r["split_group_id"] for r in labels})
    raw = rows_for(cur, runs, "controlled_diversity_v1")
    by_id = {r["id"]: r for r in raw}
    lab = []
    for label, saved, rule in zip(labels, report["cases"], baseline, strict=True):
        identity = (label["split_group_id"], label["service"], label["label"])
        row = by_id[int(label["fault_label_id"])]
        if ((saved["run"], saved["service"], saved["truth"]) != identity
                or (row["run_id"], row["service"], row["fault_type"]) != identity
                or row["incident_id"] != int(label["incident_id"])
                or row["detected_at"] != datetime.fromisoformat(label["window_start"])):
            raise ValueError("Prediction and telemetry do not match")
        result = replay(cur, row, saved["incident"])
        if result["rule"] != rule:
            raise ValueError("Rule replay differs from recorded baseline")
        lab.append(result)

    search = []
    for run in sorted({r["run"] for r in report["search"]}):
        if run in runs:
            raise ValueError("Search cases must be excluded from training")
        rows = rows_for(cur, [run], "controlled_search_v1")
        validate_search(rows)
        predictions = [r for r in report["search"] if r["run"] == run]
        for row, prediction in zip(rows, predictions, strict=True):
            if (prediction["incident"], prediction["truth"]) != (row["incident_id"], row["fault_type"]):
                raise ValueError("Search incident mismatch")
            search.append(replay(cur, row, prediction))

    faults = [r for r in search if r["truth"] != CONTROL]
    return dict(lab=compare(lab), search=compare(faults),
                search_controls_with_alert=sum(r["truth"] == CONTROL and r["incident"] is not None for r in search),
                lab_reasons=dict(Counter(r["reason"] for r in lab)), lab_cases=lab, search_cases=search)


def main():
    saved = json.loads((OUTPUT/f"{SCHEMA}.json").read_text(encoding="utf8"))
    with closing(psycopg2.connect(local_database_url())) as db:
        db.set_session(readonly=True, isolation_level="REPEATABLE READ")
        with db.cursor(cursor_factory=RealDictCursor) as cur:
            report = evaluate(cur, saved)
    (OUTPUT/"hybrid_diagnosis_v1.json").write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf8")
    print({k: v for k, v in report.items() if not k.endswith("_cases")})


if __name__ == "__main__":
    main()
