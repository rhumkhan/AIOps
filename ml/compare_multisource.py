"""Offline experiment. Hold out a local run or an archive day at a time."""

import argparse
import json
from collections import Counter
from pathlib import Path

import numpy as np
from sklearn.base import clone
from sklearn.dummy import DummyClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import f1_score
from sklearn.model_selection import LeaveOneGroupOut
from sklearn.tree import DecisionTreeClassifier

from api.request_features import EXTENDED_COLUMNS, EXTENDED_SCHEMA, MIN_SCORE, outside_range
from .evaluate_aiops2025 import SEED, load_data
from .summarize_request_lab import summarize
from .train_request_model import request_rows

OUT = Path("ml/outputs")


def lab_data(rows, runs):
    expected = Counter((run, label) for run in runs for label in ("code error", "network delay"))
    if len(set(runs)) < 2 or len(set(runs)) != len(runs):
        raise ValueError("Need at least two distinct runs without duplicates")
    if Counter((r["run"], r["label"]) for r in rows) != expected:
        raise ValueError("Expected both fault labels exactly once per selected run")
    if any(set(r["features"]) != set(EXTENDED_COLUMNS) for r in rows):
        raise ValueError("Expected exactly the V2 feature columns")
    x = np.array([[r["features"][key] for key in EXTENDED_COLUMNS] for r in rows], dtype=float)
    if not np.isfinite(x).all() or (x < 0).any():
        raise ValueError("Invalid local features")
    return x, np.array([r["label"] for r in rows]), np.array([r["run"] for r in rows])


def folds(groups, benchmark_size, local_test, mixed):
    benchmark = np.arange(len(groups)) < benchmark_size
    test_pool = np.flatnonzero(~benchmark if local_test else benchmark)
    train_pool = np.arange(len(groups)) if mixed else np.flatnonzero(benchmark)
    for _, held in LeaveOneGroupOut().split(test_pool, groups=groups[test_pool]):
        test = test_pool[held]
        yield train_pool[groups[train_pool] != groups[test[0]]], test


def classifiers():
    return {
        "majority": DummyClassifier(strategy="most_frequent"),
        "tree": DecisionTreeClassifier(max_depth=4, min_samples_leaf=8,
                                       class_weight="balanced", random_state=SEED),
        "logistic": make_pipeline(StandardScaler(), LogisticRegression(
            class_weight="balanced", max_iter=2000, random_state=SEED)),
        "forest": RandomForestClassifier(n_estimators=200, class_weight="balanced",
                                         random_state=SEED, n_jobs=1),
    }


def distribution(y, benchmark_size):
    external, local = Counter(y[:benchmark_size]), Counter(y[benchmark_size:])
    return {str(k): dict(benchmark=external[k], local=local[k], total=external[k]+local[k])
            for k in sorted(external.keys() | local.keys())}


def compare(x, y, groups, keys, benchmark_size, local_test, mixed, algorithm="forest"):
    results = []
    estimator = classifiers()[algorithm]
    for train, test in folds(groups, benchmark_size, local_test, mixed):
        model = clone(estimator).fit(x[train], y[train])
        lower, upper = x[train].min(axis=0), x[train].max(axis=0)
        for i, scores in zip(test, model.predict_proba(x[test]), strict=True):
            first = str(model.classes_[scores.argmax()])
            outside = outside_range(x[i], lower, upper, EXTENDED_COLUMNS)
            status = "outside_range" if outside else "low_score" if scores.max() < MIN_SCORE else "issued"
            results.append(dict(case=keys[i], group=groups[i], truth=y[i], raw_first=first,
                                status=status, outside=outside, score=float(scores.max())))
    issued = [r for r in results if r["status"] == "issued"]
    correct = sum(r["truth"] == r["raw_first"] for r in issued)
    truth = [r["truth"] for r in results]
    first = [r["raw_first"] for r in results]
    return dict(total=len(results), raw_correct=sum(a == b for a, b in zip(truth, first)),
                macro_f1=float(f1_score(truth, first, labels=sorted(set(truth)), average="macro")),
                statuses=dict(Counter(r["status"] for r in results)), correct_issued=correct,
                coverage=len(issued)/len(results), accuracy_issued=correct/len(issued) if issued else None,
                cases=results)


def lab_control(x, y, runs):
    """Two known scenarios only. Check how easily one symptom separates them."""
    errors = x[:, [EXTENDED_COLUMNS.index("server_error_rate.max")]]
    correct = 0
    for train, held in LeaveOneGroupOut().split(errors, groups=runs):
        tree = DecisionTreeClassifier(max_depth=1, random_state=SEED).fit(errors[train], y[train])
        correct += int((tree.predict(errors[held]) == y[held]).sum())
    return dict(feature="server_error_rate.max", raw_correct=correct, total=len(y))


def training_data():
    ids, days, columns, matrix, labels, digest = load_data(Path("ml/data/aiops2025"), OUT)
    external, pos = request_rows(columns, matrix, EXTENDED_SCHEMA)
    runs = json.loads((OUT/"request_lab_summary.json").read_text(encoding="utf-8-sig"))["runs"]
    reports = [json.loads((OUT/f"request_lab_{r}_ablation.json").read_text(encoding="utf8")) for r in runs]
    if summarize(reports)["runs"] != sorted(runs):
        raise ValueError("Lab report IDs differ from selected runs")
    rows = json.loads((OUT/"request_lab_vectors.json").read_text(encoding="utf8"))
    local, faults, groups = lab_data(rows, runs)
    control = lab_control(local, faults, groups)
    target = labels["fault_type"][pos]
    if not set(faults) <= set(target):
        raise ValueError("Unmatched fault types")
    x = np.vstack((external, local))
    y = np.concatenate((target, faults))
    groups = np.array(["day/" + str(days[i]) for i in pos] + ["run/" + r for r in groups])
    keys = [ids[i] for i in pos] + [f"{r['run']}/{i}" for i, r in enumerate(rows)]
    return x, y, groups, keys, len(pos), digest, runs, control


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--algorithms", action="store_true",
                        help="Compare four classifiers using mixed training on the same splits")
    args = parser.parse_args()
    x, y, groups, keys, benchmark_size, digest, runs, control = training_data()
    print("Two-class lab control", control, flush=True)
    report = dict(benchmark_groundtruth=digest, runs=runs, seed=SEED, min_score=MIN_SCORE,
                  lab_only_control=control,
                  source="AgenticOpsEval AIOps Challenge 2025 (CC BY-NC 4.0) and local request lab")
    report["distribution"] = distribution(y, benchmark_size)
    modes = ([(algorithm, True, algorithm) for algorithm in classifiers()] if args.algorithms else
             [("external_only", False, "forest"), ("mixed", True, "forest")])
    for name, local_test in (("local", True), ("benchmark", False)):
        report[name] = {}
        for mode, mixed, algorithm in modes:
            stats = compare(x, y, groups, keys, benchmark_size, local_test, mixed, algorithm)
            report[name][mode] = stats
            print(name, mode, {k: v for k, v in stats.items() if k != "cases"}, flush=True)
    filename = "algorithm_comparison.json" if args.algorithms else "multisource_comparison.json"
    (OUT / filename).write_text(
        json.dumps(report, indent=2, allow_nan=False), encoding="utf8")


if __name__ == "__main__":
    main()
