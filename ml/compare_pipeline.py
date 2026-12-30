"""Compare pipeline detectors on fresh, disjoint batch executions. Never write to live tables."""

from collections import Counter
from contextlib import closing
import argparse
import json
import random
from uuid import uuid4

import psycopg2
from psycopg2.extras import Json, RealDictCursor, execute_values
import sklearn
import yaml

from api import pipeline, pipeline_model, pipeline_robust
from api.run_local import local_database_url
from .validate_pipeline import ROOT, counts, measure, metrics

METHODS = ("rule", "original_forest", "mad", "directional_forest", "combined",
           "calibrated_mad", "rule_or_calibrated", "corroborated")
WORKLOADS = ("sqlite", "gzip", "json")


def summary(rows, method):
    values = counts(rows, method)
    tp, fp, fn = values["tp"], values["fp"], values["fn"]
    def ratio(num, denom):
        return num/denom if denom else None

    hits = Counter(r["fault"] for r in rows if r[method] is True)
    return dict(**values, partial_hits=hits["partial_output"], delay_hits=hits["delay"],
                moderate_hits=hits["moderate_drop"],
                precision=ratio(tp, tp+fp), recall=ratio(tp, tp+fn),
                f1=ratio(2*tp, 2*tp+fp+fn),
                coverage=ratio(len(rows)-values["withheld"], len(rows)))


def decision(status):
    if status in ("within_baseline", "unusual"):
        return status == "unusual"
    return None


def evaluate(records, extended=False):
    n = pipeline_robust.REQUIRED
    expected = ["reference"]*pipeline_robust.FIT_SIZE + ["calibration"]*pipeline_robust.CALIBRATION_SIZE
    expected_tests = {"control": 32, "delay": 16, "partial_output": 16}
    if extended:
        expected_tests["moderate_drop"] = 16
    if (len({r["run"] for r in records}) != len(records)
            or [r["fault"] for r in records[:n]] != expected
            or any(a["when"] >= b["when"] for a, b in zip(records, records[1:]))
            or any(r["measurements"]["failed"] for r in records[:n])
            or Counter(r["fault"] for r in records[n:]) != expected_tests):
        raise ValueError("Incomplete, overlapping or unordered executions")
    prior = [r["measurements"] for r in records[:n]]
    results = []
    for case in records[n:]:
        # Every method gets exactly the same history cutoff. Never append test examples.
        report = pipeline_model.assess(case["measurements"], prior, experiment=True)
        comparison = report["comparison"]
        rule = bool(report["rule_signals"])
        calibrated = decision(comparison["calibrated_mad"]["status"])
        original = decision(report["model"]["status"])
        results.append(dict(**case, rule=rule, original_forest=original,
                            calibrated_mad=calibrated, rule_or_calibrated=rule or calibrated,
                            corroborated=rule or (calibrated and original),
                            original_score=report["model"]["score"],
                            mad=decision(comparison["mad"]["status"]),
                            directional_forest=decision(comparison["directional_forest"]["status"]),
                            combined=decision(comparison["combined"]), details=comparison))
    return dict(baseline=records[:n], results=results,
                summary={m: summary(results, m) for m in METHODS})


def collect(cur, kind, seed, cfg, extended=False):
    rng = random.Random(seed)
    tests = ["control"]*32 + ["delay"]*16 + ["partial_output"]*16
    if extended:
        tests += ["moderate_drop"]*16
    rng.shuffle(tests)
    plan = ["reference"]*pipeline_robust.FIT_SIZE + ["calibration"]*pipeline_robust.CALIBRATION_SIZE + tests
    cur.execute("INSERT INTO services (name,base_url) VALUES (%s,'local') RETURNING id", (kind,))
    sid = cur.fetchone()["id"]
    for fault in plan:
        run = str(uuid4())
        start, end, seconds, n = measure(kind, fault, rng)
        cur.execute("""INSERT INTO fault_labels (service_id,run_id,scenario,fault_type,start_time,end_time)
                       VALUES (%s,%s,%s,%s,%s,%s)""",
                    (sid, run, "batch_validation_v3" if extended else "batch_validation_v2", fault, start, end))
        execute_values(cur, """INSERT INTO metrics(service_id,name,value,labels,collected_at) VALUES %s""",
                       [(sid, k, v, Json(tags), end) for k, v, tags in metrics(cfg, run, seconds, n)])

    cur.execute("""SELECT collected_at, name, value, labels FROM metrics
                   WHERE service_id=%s ORDER BY collected_at""", (sid,))
    polls = {}
    for r in cur.fetchall():
        polls.setdefault(r["collected_at"], []).append((r["name"], r["value"], r["labels"]))
    cur.execute("SELECT run_id, fault_type FROM fault_labels WHERE service_id=%s", (sid,))
    labels = {r["run_id"]: r["fault_type"] for r in cur.fetchall()}
    state, records = {}, []
    for when, samples in polls.items():
        row, = pipeline_model.observations(samples, cfg, state)
        records.append(dict(when=when.isoformat(), run=row["instance"],
                            fault=labels[row["instance"]], measurements=row))
    return records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--extended", action="store_true", help="Use fresh seeds and add 35 percent reductions")
    extended = parser.parse_args().extended
    cfg = yaml.safe_load((ROOT/"registry"/"pipeline-lab.yaml").read_text(encoding="utf8"))
    with closing(psycopg2.connect(local_database_url())) as db:
        with db.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("CREATE TEMP TABLE lab_session (id int)")
            cur.execute("SET LOCAL search_path TO pg_temp")
            cur.execute((ROOT/"db"/"init.sql").read_text(encoding="utf8"))
            seed = 19801 if extended else 8901
            batches = {kind: collect(cur, kind, seed+i, cfg, extended) for i, kind in enumerate(WORKLOADS)}
        db.rollback()
    workloads = {}
    for kind, rows in batches.items():
        workloads[kind] = evaluate(rows, extended)
        print(kind, {m: (s["tp"], s["fp"]) for m, s in workloads[kind]["summary"].items()}, flush=True)
    test = [r for w in workloads.values() for r in w["results"]]
    overall = {m: summary(test, m) for m in METHODS}
    report = dict(version=pipeline.VERSION, sklearn=sklearn.__version__, summary=overall, workloads=workloads)
    output = ROOT/"ml"/"outputs"/("pipeline_extended_v3.json" if extended else "pipeline_comparison_repeat.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf8")
    print(json.dumps(overall, indent=2))


if __name__ == "__main__":
    main()
