"""Evaluate AIOps2025 diagnosis with one complete archive day held out per fold."""

import argparse
import csv
import json
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

import joblib
import numpy as np
import sklearn
from sklearn.base import clone
from sklearn.dummy import DummyClassifier
from sklearn.ensemble import RandomForestClassifier
from sklearn.impute import SimpleImputer
from sklearn.metrics import accuracy_score, balanced_accuracy_score, classification_report, confusion_matrix
from sklearn.model_selection import LeaveOneGroupOut, cross_val_predict
from sklearn.pipeline import make_pipeline
from sklearn.tree import DecisionTreeClassifier

if __package__:
    from .extract_aiops2025_features import FEATURE_SCHEMA_VERSION, FEATURE_WINDOW_SECONDS
    from .inspect_aiops2025 import UTC_PLUS_8, _load_ground_truth, _sha256
else:
    from extract_aiops2025_features import FEATURE_SCHEMA_VERSION, FEATURE_WINDOW_SECONDS
    from inspect_aiops2025 import UTC_PLUS_8, _load_ground_truth, _sha256

SEED = 42
TARGETS = ("fault_type", "instance_type")
SIGNALS = ("metrics", "logs", "traces")


def read_cases(path):
    rows = {}
    with path.open(encoding="utf-8", newline="") as source:
        reader = csv.DictReader(source)
        if not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames):
            raise ValueError(f"Empty or duplicate column names in {path}")
        for row in reader:
            key = row.pop("case_id", None)
            if not key or key in rows or None in row or None in row.values():
                raise ValueError(f"Missing or duplicate ID or malformed record at {path}:{reader.line_num}")
            rows[key] = row
    return rows


def load_data(root, output):
    features = read_cases(output / "aiops2025_features.csv")
    metadata = read_cases(output / "aiops2025_metadata.csv")
    truth_file = root / "groundtruth.jsonl"
    truth = {case["case_id"]: case for case in _load_ground_truth(truth_file)}
    inputs = json.loads((root / "input.json").read_text(encoding="utf-8"))
    if (set(features) != set(metadata) or set(features) != set(truth)
            or Counter(item["uuid"] for item in inputs) != Counter(truth.keys())):
        raise ValueError("Case IDs must match across inputs, ground truth, features and metadata")
    digest = _sha256(truth_file)
    ids = sorted(truth, key=lambda key: truth[key]["start_time_utc"])
    previous_end = None
    for key in ids:
        row = metadata[key]
        start = datetime.fromisoformat(truth[key]["start_time_utc"])
        end = start + timedelta(seconds=FEATURE_WINDOW_SECONDS)
        day = start.astimezone(UTC_PLUS_8).date()
        if (row["groundtruth_sha256"] != digest or row["feature_schema_version"] != FEATURE_SCHEMA_VERSION
                or any(row[t] != truth[key][t] for t in TARGETS)
                or day.isoformat() != row["archive_date_cst"]
                or (end - timedelta(microseconds=1)).astimezone(UTC_PLUS_8).date() != day
                or datetime.fromisoformat(row["feature_window_start_utc"]) != start
                or datetime.fromisoformat(row["feature_window_end_utc"]) != end
                or (previous_end and start < previous_end)):
            raise ValueError(f"Invalid provenance, label or overlapping window for {key}")
        previous_end = end
    # Cumulative counter levels can identify a deployment's age. We have no
    # per-entity reset tracking for these benchmark series.
    columns = sorted(name for name in features[ids[0]]
                     if name.startswith(("metrics.", "logs.", "traces.", "coverage."))
                     and "_total." not in name)
    matrix = np.array([[float(features[key][col] or "nan") for col in columns] for key in ids])
    if not columns or np.isinf(matrix).any():
        raise ValueError("Missing features or infinite telemetry values")
    for signal in SIGNALS:
        present = matrix[:, columns.index(f"coverage.{signal}_present")]
        if not np.array_equal(present, [int(metadata[key][f"has_{signal}"]) for key in ids]):
            raise ValueError(f"Inconsistent {signal} coverage")
        # Missing telemetry is distinct from observing zero events.
        mask = [col.startswith(signal + ".") for col in columns]
        matrix[np.ix_(present == 0, mask)] = np.nan
    groups = np.array([metadata[key]["archive_date_cst"] for key in ids])
    labels = {target: np.array([metadata[key][target] for key in ids]) for target in TARGETS}
    return ids, groups, columns, matrix, labels, digest

def scores(y, predicted):
    classes = np.unique(y)
    details = classification_report(y, predicted, output_dict=True, zero_division=0)
    return {
        "accuracy": accuracy_score(y, predicted),
        "balanced_accuracy": balanced_accuracy_score(y, predicted),
        "macro_f1": details["macro avg"]["f1-score"],
        "per_class": {label: details[label] for label in classes},
        "confusion_matrix_order": classes.tolist(),
        "confusion_matrix": confusion_matrix(y, predicted, labels=classes).tolist(),
    }


def evaluate(output, ids, groups, columns, matrix, labels, digest):
    folds = list(LeaveOneGroupOut().split(matrix, groups=groups))
    presence = {s: matrix[:, columns.index(f"coverage.{s}_present")].astype(bool) for s in SIGNALS}
    coverage = {signal: int(mask.sum()) for signal, mask in presence.items()}
    all_signals = np.logical_and.reduce(list(presence.values()))
    report = {
        "dataset": "AIOps Challenge 2025, AgenticOpsEval",
        "license": "CC BY-NC 4.0",
        "groundtruth_sha256": digest,
        "feature_schema": FEATURE_SCHEMA_VERSION,
        "window_seconds": FEATURE_WINDOW_SECONDS,
        "sklearn": sklearn.__version__,
        "seed": SEED,
        "case_count": len(ids),
        "input_columns": len(columns),
        "cases_with_signal": coverage,
        "cases_with_all_signals": int(all_signals.sum()),
        "missing_by_feature": dict(zip(columns, np.isnan(matrix).sum(axis=0).tolist())),
        "cases_by_held_out_day": dict(Counter(groups)),
        "targets": {},
    }
    print(f"{len(ids)} cases, {len(folds)} held-out days, {len(columns)} input columns")
    print("Cases with telemetry", coverage, flush=True)
    predictions = {"case_id": ids, "held_out_day": groups}
    estimators = {
        "majority": DummyClassifier(strategy="most_frequent"),
        "threshold_tree": DecisionTreeClassifier(max_depth=4, min_samples_leaf=8, random_state=SEED),
        "random_forest": RandomForestClassifier(
            n_estimators=200, class_weight="balanced", random_state=SEED, n_jobs=2,
        ),
    }
    fitted = {}
    for target, y in labels.items():
        predictions[target] = y
        result = report["targets"][target] = {
            "support": dict(Counter(y)),
            "absent_from_training": {
                groups[test[0]]: sorted(set(y[test]) - set(y[train]))
                for train, test in folds if set(y[test]) - set(y[train])
            },
            "models": {},
        }
        for name, estimator in estimators.items():
            pipeline = make_pipeline(
                SimpleImputer(strategy="median", keep_empty_features=True), clone(estimator)
            )
            predicted = cross_val_predict(pipeline, matrix, y, cv=folds)
            predictions[f"{target}_{name}"] = predicted
            stats = scores(y, predicted)
            stats["accuracy_by_coverage"] = {
                key: accuracy_score(y[mask], predicted[mask])
                for key, mask in (("complete", all_signals), ("partial", ~all_signals))
                if mask.any()
            }
            result["models"][name] = stats
            print(target, name, {k: round(stats[k], 4) for k in
                                 ("accuracy", "balanced_accuracy", "macro_f1")}, flush=True)
        # Scores above use only held-out predictions. Fit separate offline models for reuse.
        fitted[target] = make_pipeline(
            SimpleImputer(strategy="median", keep_empty_features=True),
            clone(estimators["random_forest"]),
        ).fit(matrix, y)

    with (output / "aiops2025_predictions.csv").open("w", newline="", encoding="utf-8") as dest:
        writer = csv.writer(dest)
        writer.writerow(predictions.keys())
        writer.writerows(zip(*predictions.values(), strict=True))
    (output / "aiops2025_evaluation.json").write_text(
        json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8",
    )
    joblib.dump({"models": fitted, "columns": columns, "schema": FEATURE_SCHEMA_VERSION,
                 "window_seconds": FEATURE_WINDOW_SECONDS, "groundtruth_sha256": digest,
                 "sklearn": sklearn.__version__, "dataset": report["dataset"], "license": report["license"]},
                output / "aiops2025_forests.joblib", compress=3)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset-root", type=Path, default=Path("ml/data/aiops2025"))
    parser.add_argument("--output-dir", type=Path, default=Path("ml/outputs"))
    args = parser.parse_args()
    evaluate(args.output_dir, *load_data(args.dataset_root, args.output_dir))


if __name__ == "__main__":
    main()
