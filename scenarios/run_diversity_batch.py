"""Collect and evaluate a resumable batch of loopback-only diversity runs."""

import argparse
import json
import os
import re
from collections import Counter
from contextlib import closing
from uuid import UUID

import psycopg2
from fastapi.encoders import jsonable_encoder

from api.diagnosis import diagnosis
from api.run_local import local_database_url
from ml.evaluate_diversity_lab import COLUMNS, EXPECTED, OUTPUT, VERSION, evaluate_run, write_csv_pair
from .run_request_lab import main as run_lab


def plan(runs, seed):
    # Each pair exchanges handlers under the same load profile. Invert the
    # profile on the second pass so each endpoint sees each fault both ways.
    rotations = (1, 5, 2, 6, 3, 7, 0, 4)
    # DiversityWorkload seeds the generator with seed + port (eight consecutive ports).
    return [dict(seed=seed+8*i, rotation=rotations[i % 8], variable=(i//2 + i//8) % 2 == 0)
            for i in range(runs)]


def save(path, data):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, indent=2, allow_nan=False), encoding="utf8")
    temp.replace(path)


def load_state(path, config):
    if not path.exists():
        return {"config": config, "attempts": [[] for _ in config["jobs"]], "completed": []}
    state = json.loads(path.read_text(encoding="utf8"))
    if state["config"] != config or len(state["attempts"]) != len(config["jobs"]):
        raise ValueError("Use the original batch settings and database or choose a new batch name")
    return state


def complete(cur, run):
    cur.execute("""SELECT count(*), count(*) FILTER (WHERE scenario='controlled_diversity_v1')
                   FROM fault_labels WHERE run_id=%s""", (run,))
    total, finished = cur.fetchone()
    if finished and (total, finished) != (8, 8):
        raise ValueError(f"Inconsistent completion markers for {run}")
    return finished == 8


def collect(state, path, cur, limit):
    runs = list(state["config"]["include"])
    for run in runs:
        if not complete(cur, run):
            raise ValueError(f"Requested run {run} is missing or incomplete")
    for job, attempts in zip(state["config"]["jobs"], state["attempts"], strict=True):
        if attempts:
            last = attempts[-1]
            if complete(cur, last):
                if last not in state["completed"]:
                    state["completed"].append(last)
                    save(path, state)
                runs.append(last)
                continue
            if last in state["completed"]:
                raise ValueError(f"Previously completed run {last} is missing from this database")
        if limit == 0:
            break

        def checkpoint(run):
            # Called under the runner's lock, before starting traffic.
            attempts.append(run)
            save(path, state)

        args = ["--diversity", "--traffic-seed", str(job["seed"]), "--rotate", str(job["rotation"])]
        if job["variable"]:
            args.append("--variable-load")
        run = run_lab(args, on_start=checkpoint)
        if not complete(cur, run):
            raise RuntimeError(f"Run {run} did not finish")
        state["completed"].append(run)
        save(path, state)
        runs.append(run)
        limit -= 1
    return runs


def local_diagnosis(incident_id):
    return jsonable_encoder(diagnosis(incident_id))


def paired_results(results):
    """Compare detection and rule evidence across both synthetic handlers."""
    pairs = {}
    for label in sorted(EXPECTED):
        pairs[label] = {}
        for handler in ("inventory", "shipping"):
            cases = [r for r in results if r["truth"] == label and r["service"].startswith(handler+"-lab-")]
            pairs[label][handler] = dict(
                injections=len(cases),
                detected=sum(r["incident"] is not None for r in cases),
                rule_matches=sum(r["match"] for r in cases),
                rule_withheld=sum(r["incident"] is not None and r["rule_hypothesis"] is None for r in cases),
                stored=sum(bool(r["stored_inputs"]) for r in cases),
            )
    return pairs


def combine(runs, base):
    if len(set(runs)) != len(runs):
        raise ValueError("Repeated run ID in batch")
    rows, results = [], []
    for run in runs:
        report, data = evaluate_run(run, fetch=local_diagnosis)
        results.extend(report["results"])
        rows.extend(data)
    statuses = Counter(r["model"]["status"] for r in results)
    outside = Counter(key for r in results if r["model"]["status"] == "outside_training_range"
                      for key in r["model"]["features"])
    labels = Counter(r["label"] for r in rows)
    summary = dict(feature_version=VERSION, inputs=len(COLUMNS), runs=runs,
                   injected=len(results), detected=sum(r["incident"] is not None for r in results),
                   resolved=sum(r["resolution_seconds"] is not None for r in results),
                   rule_matches=sum(r["match"] for r in results),
                   rule_withheld=sum(r["incident"] is not None and r["rule_hypothesis"] is None for r in results),
                   model_statuses=dict(statuses), outside_range_by_feature=dict(outside.most_common()),
                   rows=len(rows), examples_by_label=dict(labels),
                   split_groups=len({r["split_group_id"] for r in rows}))
    write_csv_pair(rows, OUTPUT, base)
    save(OUTPUT / f"{base}_summary.json", dict(summary, by_fault_and_handler=paired_results(results)))
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch", required=True)
    parser.add_argument("--resume", action="store_true", help="Use saved settings, requires --limit")
    parser.add_argument("--include", nargs="+", type=UUID, default=[], help="Existing completed run IDs")
    parser.add_argument("--runs", type=int, help="Number of new runs in the full plan")
    parser.add_argument("--seed", type=int)
    parser.add_argument("--limit", type=int, help="Maximum new runs this invocation, zero for export only")
    parser.add_argument("--plan", action="store_true", help="Show schedule without touching the database")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", args.batch):
        parser.error("Use 1 to 64 letters, digits, underscores or hyphens for --batch")
    base = f"diversity_batch_{args.batch}"
    path = OUTPUT / f"{base}_state.json"
    if args.resume:
        if args.runs is not None or args.seed is not None or args.include or args.limit is None:
            parser.error("Use --resume with --limit and omit --runs, --seed and --include")
        if not path.is_file():
            parser.error("No checkpoint for this batch")
        config = json.loads(path.read_text(encoding="utf8"))["config"]
        args.include = [UUID(run) for run in config["include"]]
        args.runs = len(config["jobs"])
        if args.runs:
            args.seed = config["jobs"][0]["seed"]
    args.runs = args.runs or 0
    if args.runs < 0 or (not args.runs and not args.include) or (args.limit is not None and args.limit < 0):
        parser.error("Specify runs or included IDs and use nonnegative counts")
    if len(set(args.include)) != len(args.include):
        parser.error("Each included run must be unique")
    jobs = plan(args.runs, 821 if args.seed is None else args.seed)
    if args.plan:
        print(f"{len(args.include)} existing and {len(jobs)} planned groups, "
              f"up to {8*len(jobs)} new examples, minimum {590*len(jobs)/60:.1f} minutes for all new runs")
        for job in jobs:
            print(job)
        return

    os.environ["DATABASE_URL"] = local_database_url()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    with closing(psycopg2.connect(os.environ["DATABASE_URL"])) as db, db.cursor() as cur:
        db.autocommit = True
        cur.execute("SELECT pg_try_advisory_lock(hashtext('aiops-diversity-batch'))")
        if not cur.fetchone()[0]:
            raise RuntimeError("Another batch is active")
        cur.execute("SELECT current_database(), inet_server_port()")
        config = dict(database=list(cur.fetchone()), version=VERSION, jobs=jobs, include=list(map(str, args.include)))
        state = load_state(path, config)
        limit = args.runs if args.limit is None else args.limit
        runs = collect(state, path, cur, limit)
        save(path, state)
        if not runs:
            print("No completed runs yet")
            return
        summary = combine(runs, base)
        print(json.dumps(summary, indent=2))
        print("Saved", OUTPUT / f"{base}_summary.json")


if __name__ == "__main__":
    main()
