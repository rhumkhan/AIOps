"""Paired offline V2 latency experiments using frozen local inputs."""

import argparse
import json
from contextlib import closing
from pathlib import Path

import numpy as np

from api.diagnosis import rank_vector
from api.request_features import EXTENDED_COLUMNS, EXTENDED_SCHEMA
from .evaluate_aiops2025 import load_data
from .train_request_model import evaluate, request_rows

OUTPUT = Path("ml/outputs")
MAX = "max_latency_seconds."
RATIO = MAX + "mean"


def transform(matrix, mode):
    if not np.isfinite(matrix).all() or matrix.shape[1] != len(EXTENDED_COLUMNS):
        raise ValueError("Expected finite V2 inputs")
    if mode == "v2":
        return matrix, EXTENDED_COLUMNS
    if mode not in ("peak_shape", "without_peak"):
        raise ValueError(mode)
    values = matrix.copy()
    if mode == "peak_shape":
        # V2 already scales every peak statistic by mean latency.
        # Divide by the scaled peak mean to cancel that denominator.
        scale = matrix[:, EXTENDED_COLUMNS.index(RATIO)]
        if np.any(scale <= 0):
            raise ValueError("Expected positive mean peak latency")
        for j, key in enumerate(EXTENDED_COLUMNS):
            if key.startswith(MAX):
                values[:, j] /= scale
    names = tuple(k for k in EXTENDED_COLUMNS if not k.startswith(MAX)
                  or (mode == "peak_shape" and k != RATIO))
    return values[:, [EXTENDED_COLUMNS.index(k) for k in names]], names


def read_vectors(ports, runs):
    import psycopg2
    from psycopg2.extensions import make_dsn
    from api.run_local import local_database_url

    rows = []
    for port in ports:
        with closing(psycopg2.connect(make_dsn(local_database_url(), port=port))) as db:
            db.set_session(readonly=True)
            with db.cursor() as cur:
                cur.execute("""SELECT run_id, label, features FROM ml_feature_windows
                               WHERE feature_version=%s AND run_id=ANY(%s)
                               ORDER BY run_id, label""", (EXTENDED_SCHEMA, runs))
                rows.extend(dict(run=run, label=label, features=features) for run, label, features in cur)
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--export-ports", type=int, nargs="+", help="Refresh vectors from local databases")
    args = parser.parse_args()
    ids, days, columns, matrix, labels, digest = load_data(Path("ml/data/aiops2025"), OUTPUT)
    x, positions = request_rows(columns, matrix, EXTENDED_SCHEMA)
    y, groups = labels["fault_type"][positions], days[positions]
    path = OUTPUT / "request_lab_vectors.json"
    runs = json.loads((OUTPUT / "request_lab_summary.json").read_text(encoding="utf8"))["runs"]
    rows = read_vectors(args.export_ports, runs) if args.export_ports else json.loads(path.read_text(encoding="utf8"))
    expected = {(run, label) for run in runs for label in ("code error", "network delay")}
    if not runs or len(rows) != len(expected) or {(r["run"], r["label"]) for r in rows} != expected:
        raise ValueError("Local vectors must match the selected paired runs")
    local = np.array([[r["features"][key] for key in EXTENDED_COLUMNS] for r in rows], dtype=float)
    if args.export_ports:
        path.write_text(json.dumps(rows, allow_nan=False), encoding="utf8")
    j = EXTENDED_COLUMNS.index(RATIO)
    report = {"peak_to_mean": {key: [float(a[:, j].min()), float(a[:, j].max())]
                              for key, a in (("benchmark", x), ("local", local))}}
    print(report)
    for mode in ("v2", "peak_shape", "without_peak"):
        train, names = transform(x, mode)
        test, _ = transform(local, mode)
        stats, pred, accepted, forest = evaluate(mode, train, y, groups, len(ids), digest, columns=names)
        bundle = dict(columns=names, lower=train.min(axis=0), upper=train.max(axis=0),
                      model=forest.set_params(n_jobs=1).fit(train, y))
        stats["local"] = [dict(run=r["run"], truth=r["label"], decision=rank_vector(bundle, v))
                          for r, v in zip(rows, test, strict=True)]
        stats["held_out"] = [dict(case=ids[i], day=str(days[i]), truth=str(y[k]),
                                  predicted=str(pred[k]), accepted=bool(accepted[k]))
                             for k, i in enumerate(positions)]
        report[mode] = stats
        print(mode, stats["accepted_correct"], "correct among", stats["accepted"], "suggestions")
    (OUTPUT / "max_latency_comparison.json").write_text(
        json.dumps(report, indent=2, allow_nan=False), encoding="utf8")


if __name__ == "__main__":
    main()
