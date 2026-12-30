"""Measure two real local batch operations and inject controlled faults in an isolated replay."""

import gzip
import json
import random
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import psycopg2
import yaml
from psycopg2.extras import Json, RealDictCursor, execute_values

from api import pipeline, pipeline_model
from api.run_local import local_database_url

ROOT = Path(__file__).resolve().parents[1]
N_TRAIN = 32


def transform(kind, batch):
    if kind == "json":
        encoded = json.dumps([{"row": line.decode("ascii")} for line in batch])
        return len(json.loads(encoded))
    if kind == "gzip":
        blob = gzip.compress(b"\n".join(batch), compresslevel=6)
        return len(gzip.decompress(blob).splitlines())
    with closing(sqlite3.connect(":memory:")) as con:
        con.execute("CREATE TABLE items (payload BLOB)")
        con.executemany("INSERT INTO items VALUES (?)", ((line,) for line in batch))
        return con.execute("SELECT count(*) FROM items").fetchone()[0]


def measure(kind, fault, rng):
    data = [rng.randbytes(32).hex().encode() for _ in range(rng.randint(850, 1150))]
    start = datetime.now(timezone.utc)
    before = time.perf_counter()
    if fault == "delay":
        time.sleep(.05)
    if fault == "partial_output":
        data = data[:len(data)//4]
    if fault == "moderate_drop":
        data = data[:len(data)*65//100]
    rows = transform(kind, data)
    elapsed = time.perf_counter() - before
    return start, datetime.now(timezone.utc), elapsed, rows


def metrics(cfg, run, duration, rows):
    stage = {cfg["stage_label"]: "transform"}
    source = {cfg["source_label"]: "batch"}
    success = {cfg["outcome_label"]: cfg["success"]}
    return [("up", 1, {}), (cfg["instance_metric"], 1, {cfg["instance_label"]: run}),
            (cfg["count"], 1, stage), (cfg["sum"], duration, stage),
            (cfg["outcomes"], 1, {**stage, **success}),
            (cfg["fetches"], 1, {**source, **success}), (cfg["records"], rows, source),
            (cfg["fallback"], 0, source)]


def counts(rows, field):
    result = dict(tp=0, fp=0, tn=0, fn=0, withheld=0)
    for r in rows:
        predicted = r[field]
        if predicted is None:
            result["withheld"] += 1
        elif r["fault"] == "control":
            result["fp" if predicted else "tn"] += 1
        else:
            result["tp" if predicted else "fn"] += 1
    return result


def experiment(cur, kind, cfg):
    rng = random.Random(42)
    tests = ["control"]*16 + ["delay"]*8 + ["partial_output"]*8
    rng.shuffle(tests)
    cur.execute("INSERT INTO services (name,base_url) VALUES (%s,'local') RETURNING id", (kind,))
    sid = cur.fetchone()["id"]
    for fault in ["reference"]*N_TRAIN + tests:
        run = str(uuid4())
        start, end, seconds, n = measure(kind, fault, rng)
        cur.execute("""INSERT INTO fault_labels (service_id,run_id,scenario,fault_type,start_time,end_time)
                       VALUES (%s,%s,'batch_validation_v1',%s,%s,%s)""", (sid, run, fault, start, end))
        execute_values(cur, """INSERT INTO metrics(service_id,name,value,labels,collected_at) VALUES %s""",
                       [(sid, k, v, Json(tags), end) for k, v, tags in metrics(cfg, run, seconds, n)])
    if pipeline.process(cur, kind, cfg) != N_TRAIN+len(tests) or pipeline.process(cur, kind, cfg):
        raise ValueError("Pipeline extraction missed or duplicated completions")
    cur.execute("""SELECT w.measurements, f.fault_type, f.run_id FROM ml_pipeline_windows w
                   JOIN fault_labels f ON f.run_id=w.instance AND f.service_id=w.service_id
                   WHERE w.service_id=%s ORDER BY w.observed_at""", (sid,))
    raw = cur.fetchall()
    if ([r["fault_type"] for r in raw] != ["reference"]*N_TRAIN + tests
            or len({r["run_id"] for r in raw}) != len(raw)):
        raise ValueError("Targets or evaluation order are inconsistent")
    # Re-evaluate against a frozen healthy prefix. No test row enters another test's fit.
    training = [r["measurements"] for r in raw[:N_TRAIN]]
    results = []
    for row in raw[N_TRAIN:]:
        result = pipeline_model.assess(row["measurements"], training)
        status = result["model"]["status"]
        rule = bool(result["rule_signals"])
        ml = status == "unusual" if status in ("unusual", "within_baseline") else None
        results.append(dict(run=row["run_id"], fault=row["fault_type"], rule=rule, ml=ml,
                            either=rule or ml, measurements=row["measurements"], model=result["model"]))
    return dict(reference_runs=N_TRAIN, test_runs=len(tests),
                comparison={k: counts(results, k) for k in ("rule", "ml", "either")},
                reference=training, results=results)


def main():
    cfg = yaml.safe_load((ROOT/"registry"/"pipeline-lab.yaml").read_text(encoding="utf8"))
    report = {}
    with closing(psycopg2.connect(local_database_url())) as db:
        with db.cursor(cursor_factory=RealDictCursor) as cur:
            # Temporary tables and rollback isolate synthetic data from operational services.
            cur.execute("CREATE TEMP TABLE lab_session (id int)")
            cur.execute("SET LOCAL search_path TO pg_temp")
            cur.execute((ROOT/"db"/"init.sql").read_text(encoding="utf8"))
            for kind in ("sqlite", "gzip"):
                report[kind] = experiment(cur, kind, cfg)
                print(kind, report[kind]["comparison"], flush=True)
        db.rollback()
    output = ROOT/"ml"/"outputs"/"pipeline_validation.json"
    output.parent.mkdir(exist_ok=True)
    output.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf8")


if __name__ == "__main__":
    main()
