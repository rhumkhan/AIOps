"""Train an opt-in request-pattern model and measure abstention by held-out day."""

import argparse
import csv
import json
from pathlib import Path

import joblib
import numpy as np
import sklearn
from sklearn.base import clone
from sklearn.dummy import DummyClassifier
from sklearn.ensemble import RandomForestClassifier
from sklearn.model_selection import LeaveOneGroupOut
from sklearn.tree import DecisionTreeClassifier

from api.request_features import (
    EXTENDED_SCHEMA, FRACTIONS, MIN_SCORE, MINUTES, PROFILES, SCHEMA, STATS, outside_range, vector,
)
from .evaluate_aiops2025 import SEED, load_data, scores


APM_NAMES = {
    "request_rate": "request", "latency_seconds": "rrt", "error_rate": "error_ratio",
    "response_rate": "response", "timeout_rate": "timeout", "max_latency_seconds": "rrt_max",
    "client_error_rate": "client_error_ratio", "server_error_rate": "server_error_ratio",
}


def request_rows(columns, matrix, schema=SCHEMA):
    # APM namespace samples are one-minute totals, durations and percentages.
    # Durations and request counts are divided by their own window mean.
    metrics, _ = PROFILES[schema]
    features, positions = [], []
    for i, row in enumerate(matrix):
        sample = dict(zip(columns, row))
        summaries = {}
        for metric in metrics:
            prefix = f"metrics.apm.{APM_NAMES[metric]}."
            if sample[prefix + "count"] != MINUTES:
                break
            scale = 100 if metric in FRACTIONS else 1
            summaries[metric] = {stat: sample[prefix + stat] / scale for stat in (*STATS, "mean")}
        if len(summaries) == len(metrics):
            features.append(vector(summaries))
            positions.append(i)
    return np.array(features), positions


def evaluate(schema, X, y, groups, total, digest, *, columns=None):
    if columns is None:
        _, columns = PROFILES[schema]
    if X.shape[1] != len(columns):
        raise ValueError("Feature matrix does not match the requested schema")
    estimators = {
        "majority": DummyClassifier(strategy="most_frequent"),
        "threshold_tree": DecisionTreeClassifier(max_depth=4, min_samples_leaf=8, random_state=SEED),
        "forest": RandomForestClassifier(n_estimators=200, class_weight="balanced",
                                         random_state=SEED, n_jobs=2),
    }
    report = {"schema": schema, "source": "AgenticOpsEval AIOps Challenge 2025",
              "license": "CC BY-NC 4.0", "groundtruth_sha256": digest,
              "sklearn": sklearn.__version__, "total": total, "usable": len(y),
              "columns": columns, "seed": SEED,
              "days": len(set(groups)), "min_score": MIN_SCORE, "models": {}}
    for name, estimator in estimators.items():
        predicted = np.empty_like(y)
        accepted = np.zeros(len(y), dtype=bool)
        for train, held in LeaveOneGroupOut().split(X, groups=groups):
            fitted = clone(estimator).fit(X[train], y[train])
            predicted[held] = fitted.predict(X[held])
            if name == "forest":
                lower, upper = X[train].min(axis=0), X[train].max(axis=0)
                scores_max = fitted.predict_proba(X[held]).max(axis=1)
                for pos, score in zip(held, scores_max):
                    accepted[pos] = score >= MIN_SCORE and not outside_range(X[pos], lower, upper, columns)
        stats = scores(y, predicted)
        report["models"][name] = stats
        print(schema, name, "accuracy", round(stats["accuracy"], 4), "macro-F1", round(stats["macro_f1"], 4))
        if name == "forest":
            report["accepted"] = int(accepted.sum())
            report["accepted_correct"] = int((predicted[accepted] == y[accepted]).sum())
            report["coverage"] = float(accepted.mean())
            report["accepted_by_prediction"] = {
                str(label): int((predicted[accepted] == label).sum()) for label in np.unique(predicted[accepted])
            }
            forest_predictions = predicted, accepted
    return report, *forest_predictions, estimators["forest"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--extended", action="store_true", help="Compare eight gauges against three on identical cases")
    args = parser.parse_args()
    output = Path("ml/outputs")
    ids, days, columns, matrix, targets, digest = load_data(Path("ml/data/aiops2025"), output)
    schema = EXTENDED_SCHEMA if args.extended else SCHEMA
    X, positions = request_rows(columns, matrix, schema)
    if not positions:
        raise SystemExit("No complete request windows found.")
    y = targets["fault_type"][positions]
    groups = days[positions]
    report, predicted, accepted, forest = evaluate(schema, X, y, groups, len(ids), digest)
    baseline_scores = [report["models"][name]["macro_f1"] for name in ("majority", "threshold_tree")]
    if args.extended:
        # All v2 vectors begin with the complete v1 features. Keep folds paired
        # even if a future dataset has fewer complete eight-gauge windows.
        base_X = X[:, :len(PROFILES[SCHEMA][1])]
        previous, old_pred, old_accepted, _ = evaluate(SCHEMA, base_X, y, groups, len(ids), digest)
        baseline_scores.append(previous["models"]["forest"]["macro_f1"])
        report["paired_baseline"] = previous
        report["corrected"] = int(((old_pred != y) & (predicted == y)).sum())
        report["regressed"] = int(((old_pred == y) & (predicted != y)).sum())
        with (output / "request_comparison.csv").open("w", newline="", encoding="utf-8") as dest:
            writer = csv.writer(dest)
            writer.writerow(("case_id", "held_out_day", "fault_type", "v1", "v1_accepted", "v2", "v2_accepted"))
            writer.writerows(zip((ids[i] for i in positions), groups, y, old_pred, old_accepted,
                                 predicted, accepted, strict=True))
        print("Corrected, regressed:", report["corrected"], report["regressed"])

    print("Usable, accepted, correct among accepted:", len(y), report["accepted"], report["accepted_correct"])
    filename = "request_v2_evaluation.json" if args.extended else "request_evaluation.json"
    (output / filename).write_text(
        json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )
    if report["models"]["forest"]["macro_f1"] <= max(baseline_scores):
        raise SystemExit("Forest did not beat all baselines on macro-F1. Skipping export.")
    folder = output / "request_model"
    folder.mkdir(exist_ok=True)
    model = forest.set_params(n_jobs=1).fit(X, y)
    bundle = {"schema": schema, "columns": report["columns"], "minutes": MINUTES,
              "sklearn": sklearn.__version__, "model": model,
              "lower": X.min(axis=0), "upper": X.max(axis=0),
              "groundtruth_sha256": digest, "source": report["source"], "license": report["license"]}
    path = folder / ("forest_v2.joblib" if args.extended else "forest.joblib")
    temporary = path.with_suffix(".tmp")
    joblib.dump(bundle, temporary, compress=3)
    temporary.replace(path)
    print("Exported", path)


if __name__ == "__main__":
    main()
