"""Build a portable replay of a completed lab run and paired benchmark results."""

import argparse
import csv
import json
from contextlib import closing
from pathlib import Path
from uuid import UUID

import psycopg2

from api.run_local import local_database_url

HERE = Path(__file__).resolve().parent
OUTPUT = HERE / "outputs"


def benchmark():
    first, second = [
        json.loads((OUTPUT / f"{name}.json").read_text(encoding="utf8"))
        for name in ("request_baseline_comparison", "request_response_ablation")
    ]
    if first["candidate"] != second["original"]:
        raise ValueError("Rebuild both experiments from the same inputs before presenting them")
    cohorts = []
    for stem in ("request_baseline_comparison", "request_response_ablation"):
        with (OUTPUT / f"{stem}.csv").open(encoding="utf8", newline="") as f:
            cohorts.append([(r["case_id"], r["day"], r["truth"], r["baseline"], r["baseline_accepted"])
                            for r in csv.DictReader(f)])
    if cohorts[0] != cohorts[1] or len(cohorts[0]) != first["candidate"]["usable"]:
        raise ValueError("Paired cases, holdout days or baseline decisions do not match")
    results = []
    for name, report in (("V2", first["original"]), ("Baseline", first["candidate"]),
                         ("Baseline without response rate", second["candidate"])):
        metrics = report["models"]["forest"]
        results.append(dict(name=name, inputs=len(report["columns"]), accuracy=metrics["accuracy"],
                            f1=metrics["macro_f1"], ranked=report["accepted"], correct=report["accepted_correct"]))
    return dict(models=results, total=first["candidate"]["usable"], days=first["candidate"]["days"],
                fault_types=len({row[2] for row in cohorts[0]}), excluded=sum(first["excluded"].values()))


def snapshot(cur, report):
    cases = []
    for entry in report["results"]:
        cur.execute(
            """SELECT f.start_time, f.end_time, i.detected_at, i.resolved_at, i.status, i.severity,
                      f.service_id, s.name, f.fault_type, f.notes
               FROM fault_labels f JOIN incidents i ON i.id=f.incident_id AND i.service_id=f.service_id
               JOIN services s ON s.id=f.service_id WHERE f.id=%s AND f.run_id=%s AND i.id=%s""",
            (entry["label_id"], report["run_id"], entry["incident_id"]))
        record = cur.fetchone()
        if not record or record[7:9] != (entry["service"], entry["fault_type"]):
            raise ValueError("This report requires the original lab database and matching run")
        start, end, detected, resolved, status, severity, sid, service, truth, notes = record
        cur.execute(
            """SELECT EXTRACT(epoch FROM (collected_at - %s))::float8,
                      MAX(value) FILTER (WHERE name='latency_seconds') * 1000,
                      MAX(value) FILTER (WHERE name='error_rate') * 100,
                      MAX(value) FILTER (WHERE name='request_rate')
               FROM metrics WHERE service_id=%s AND collected_at >= %s - interval '270 seconds'
                 AND collected_at < %s + interval '170 seconds'
                 AND name IN ('latency_seconds','error_rate','request_rate')
               GROUP BY collected_at HAVING COUNT(DISTINCT name)=3 ORDER BY collected_at""",
            (start, sid, start, end))
        series = [[round(x, 4) for x in row] for row in cur.fetchall()]
        if not any(0 <= row[0] <= (end - start).total_seconds() for row in series):
            raise ValueError("Missing complete scrapes during the injected fault")
        cur.execute("""SELECT count(*) FROM incidents WHERE service_id=%s
                       AND detected_at >= %s - interval '270 seconds'
                       AND detected_at < %s AND source='threshold_metric_request_violations'""",
                    (sid, start, start))
        alerts = cur.fetchone()[0]
        decisions = []
        for name, row in (("V2 · API", entry), ("Baseline · 48", entry["baseline"]),
                          ("Reduced · 42", entry["without_response"])):
            result = row["model_output"]
            decisions.append(dict(name=name, first=row["prediction"], status=result["status"],
                                  outside=result.get("features", [])))
        cases.append(dict(id=entry["incident_id"], service=service, label=entry["label_id"], truth=truth,
                          start=start.isoformat(), duration=(end-start).total_seconds(), series=series,
                          delay=(detected-start).total_seconds(), status=status, severity=severity,
                          resolved=(resolved-start).total_seconds() if resolved else None,
                          alerts=alerts, findings=entry.get("request_evidence", {}).get("findings", []),
                          decisions=decisions, notes=notes))
    return cases


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id", type=UUID)
    args = parser.parse_args()
    report = json.loads((OUTPUT / f"request_lab_{args.run_id}_ablation.json").read_text(encoding="utf8"))
    if report["run_id"] != str(args.run_id) or not report["results"]:
        raise ValueError("Invalid or empty run")
    with closing(psycopg2.connect(local_database_url())) as db:
        db.set_session(readonly=True, isolation_level="REPEATABLE READ")
        with db.cursor() as cur:
            cases = snapshot(cur, report)
    data = dict(run=report["run_id"], cases=cases, benchmark=benchmark())
    template = (HERE / "defense_template.html").read_text(encoding="utf8")
    encoded = json.dumps(data, allow_nan=False).replace("<", "\\u003c")
    path = OUTPUT / f"defense_{args.run_id}.html"
    path.write_text(template.replace("__LAB_JSON__", encoded), encoding="utf8")
    print("Saved", path)


if __name__ == "__main__":
    main()
