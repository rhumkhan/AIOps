"""Rebuild and test a local candidate using only incident detection as the time anchor."""

import csv
import hashlib
import json
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta

import joblib
import numpy as np
import psycopg2
import sklearn
from psycopg2.extras import RealDictCursor

from api.run_local import local_database_url
from .evaluate_export_lab import validate as validate_export
from .evaluate_hybrid import compare, replay, rows_for
from .evaluate_search_lab import CONTROL, validate as validate_search
from .train_diversity_model import audit, splits
from .train_selective_diagnosis import (COLUMNS, HEALTHY, OUTPUT, decide, extract, fit,
                                         training_rows)


def aligned_rows(cur, labels, runs):
    rows = rows_for(cur, runs, "controlled_diversity_v1")
    indexed = {r["id"]: r for r in rows}
    if len(rows) != len(labels):
        raise ValueError("Lab database and batch size differ")
    ordered = []
    for label in labels:
        r = indexed[int(label["fault_label_id"])]
        if (r["incident_id"] != int(label["incident_id"]) or r["fault_type"] != label["label"]
                or r["service"] != label["service"] or r["run_id"] != label["split_group_id"]
                or r["detected_at"] != datetime.fromisoformat(label["window_start"])
                or not r["start_time"] <= r["detected_at"] <= r["start_time"] + timedelta(seconds=30)):
            raise ValueError("Unaligned training incident")
        ordered.append(r)
    return ordered


def paired_inputs(cur, rows):
    # The injection timestamp is never available to a real request.
    return np.asarray([extract(cur, dict(r, start_time=r["detected_at"])) for r in rows])


def cross_validate(pairs, labels):
    truth = [r["label"] for r in labels]
    predictions = [None] * len(labels)
    for train, test in splits(labels, hold_handler=True):
        bundle = fit(pairs, truth, train)
        for i in test:
            if predictions[i] is not None:
                raise ValueError("Duplicate validation row")
            predictions[i] = tuple(decide(bundle, x) for x in pairs[i])
    if None in predictions:
        raise ValueError("Missing validation row")
    return predictions


def score(cur, rows, predictions):
    results = []
    for row, (control, fault) in zip(rows, predictions, strict=True):
        result = replay(cur, row, fault)
        results.append(dict(result, healthy_decision=control["decision"],
                            raw_score=fault["score"], outside_range=fault["outside_range"]))
    return dict(methods=compare(results), controls=len(results),
                healthy=sum(r["healthy_decision"] == HEALTHY for r in results), cases=results)


def other_workloads(cur, bundle, scenario):
    cur.execute("SELECT DISTINCT run_id FROM fault_labels WHERE scenario=%s ORDER BY run_id", (scenario,))
    runs = [r["run_id"] for r in cur.fetchall()]
    if not runs or set(runs).intersection(bundle["runs"]):
        raise ValueError("Expected independent workload runs")
    results, alerts = [], 0
    for run in runs:
        rows = rows_for(cur, [run], scenario)
        if scenario == "controlled_search_v1":
            validate_search(rows)
        else:
            validate_export(run, rows, bundle)
        for r in rows:
            if r["fault_type"] == CONTROL:
                cur.execute("""SELECT COUNT(*) AS n FROM incidents WHERE service_id=%s
                               AND detected_at BETWEEN %s AND %s""",
                            (r["service_id"], r["start_time"], r["end_time"]+timedelta(seconds=170)))
                alerts += cur.fetchone()["n"]
                continue
            prediction = None
            if r["detected_at"] is not None:
                prediction = decide(bundle, paired_inputs(cur, [r])[0, 1])
            results.append(replay(cur, r, prediction))
    return dict(runs=runs, controls=len(runs), healthy_alerts=alerts, methods=compare(results),
                missed=sum(r["incident"] is None for r in results), cases=results)


def save_matrix(folder, pairs, labels):
    x, y = training_rows(pairs, [r["label"] for r in labels], np.arange(len(labels)))
    with (folder/"features.csv").open("w", encoding="utf8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(COLUMNS)
        writer.writerows(x)
    with (folder/"targets.csv").open("w", encoding="utf8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(("row_index", "group", "service", "paired_incident_id", "target"))
        for i, target in enumerate(y):
            r = labels[i//2]
            writer.writerow((i, r["split_group_id"], r["service"], r["incident_id"], target))
    return dict(rows=len(y), columns=len(COLUMNS), targets=dict(Counter(y)))


def main():
    _, labels, _ = audit(OUTPUT, "diversity_batch_rotation_v1")
    runs = sorted({r["split_group_id"] for r in labels})
    with closing(psycopg2.connect(local_database_url())) as db:
        db.set_session(readonly=True, isolation_level="REPEATABLE READ")
        with db.cursor(cursor_factory=RealDictCursor) as cur:
            rows = aligned_rows(cur, labels, runs)
            pairs = paired_inputs(cur, rows)
            cases = cross_validate(pairs, labels)
            print("Cross-validated", len(cases), "pairs across", len(runs), "runs", flush=True)
            lab = score(cur, rows, cases)
            bundle = fit(pairs, [r["label"] for r in labels], np.arange(len(labels)))
            bundle["runs"] = runs
            search = other_workloads(cur, bundle, "controlled_search_v1")
            export = other_workloads(cur, bundle, "controlled_export_v1")
    folder = OUTPUT / "detection_time"
    folder.mkdir(exist_ok=True)
    matrix = save_matrix(folder, pairs, labels)
    joblib.dump(bundle, folder/"candidate.joblib")
    hashes = {name: hashlib.sha256((folder/name).read_bytes()).hexdigest()
              for name in ("features.csv", "targets.csv", "candidate.joblib")}
    report = dict(anchor="detected_at", sklearn=sklearn.__version__, runs=len(runs),
                  matrix=matrix, sha256=hashes, lab=lab, search=search, export=export)
    (folder/"evaluation.json").write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf8")
    for name in ("lab", "search", "export"):
        print(name, report[name]["methods"])
    print("Offline candidate only.", folder)


if __name__ == "__main__":
    main()
