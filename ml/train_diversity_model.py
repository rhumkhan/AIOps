"""Train and evaluate local diagnostic candidates without changing the live API."""

import argparse
import csv
import json
import re
from collections import Counter
from datetime import datetime, timedelta
from uuid import UUID

import joblib
import numpy as np
from sklearn.metrics import f1_score

from api.request_features import EXTENDED_COLUMNS, MIN_SCORE, outside_range
from .evaluate_diversity_lab import COLUMNS, EXPECTED, OUTPUT, VERSION

PROFILES = {"request": EXTENDED_COLUMNS, "operational": COLUMNS[len(EXTENDED_COLUMNS):], "full": COLUMNS}
HANDLERS = ("inventory", "shipping")


def read_pair(folder, prefix):
    with (folder / f"{prefix}_features.csv").open(encoding="utf8", newline="") as f:
        reader = csv.reader(f)
        if tuple(next(reader)) != COLUMNS:
            raise ValueError("Unexpected diagnostic input columns or order")
        matrix = np.asarray(list(reader), dtype=float)
    with (folder / f"{prefix}_labels.csv").open(encoding="utf8", newline="") as f:
        labels = list(csv.DictReader(f))
    if matrix.shape != (len(labels), len(COLUMNS)) or not np.isfinite(matrix).all():
        raise ValueError("Incomplete or non-finite feature matrix")
    if any(int(r["row_index"]) != i for i, r in enumerate(labels)):
        raise ValueError("Label row index does not match feature order")
    return matrix, labels


def audit(folder, base):
    matrix, labels = read_pair(folder, base)
    summary = json.loads((folder / f"{base}_summary.json").read_text(encoding="utf8"))
    runs = summary["runs"]
    if (summary["feature_version"] != VERSION or len(set(runs)) != len(runs)
            or len(labels) != len(EXPECTED)*len(runs) or summary["rows"] != len(labels)):
        raise ValueError("Expected complete, distinct runs of the same feature version")
    for field in ("fault_label_id", "incident_id"):
        if len({int(row[field]) for row in labels}) != len(labels):
            raise ValueError(f"Duplicate {field}")
    offset, rules, intervals = 0, [], []
    endpoints = {f"{h}-lab-{i}" for h in HANDLERS for i in range(1, 5)}
    for run in runs:
        prefix = f"diversity_lab_{UUID(run)}"
        values, group = read_pair(folder, prefix)
        report = json.loads((folder / f"{prefix}.json").read_text(encoding="utf8"))
        if (report["run_id"] != run or report["feature_version"] != VERSION
                or len(group) != len(EXPECTED) or {r["label"] for r in group} != EXPECTED
                or {r["service"] for r in group} != endpoints
                or not np.array_equal(matrix[offset:offset+len(group)], values)):
            raise ValueError(f"Invalid or mismatched run {run}")
        starts = []
        for row, result in zip(group, report["results"], strict=True):
            if (row["split_group_id"] != run or labels[offset] != dict(row, row_index=str(offset))
                    or result["incident"] != int(row["incident_id"])
                    or result["label_id"] != int(row["fault_label_id"])
                    or result["truth"] != row["label"] or result["service"] != row["service"]
                    or result["stored_inputs"] != len(COLUMNS)):
                raise ValueError(f"Unaligned evidence at row {offset}")
            start = datetime.fromisoformat(row["window_start"])
            if start.tzinfo is None or datetime.fromisoformat(row["window_end"]) - start != timedelta(minutes=5):
                raise ValueError("Expected five-minute windows")
            starts.append(start)
            rules.append(result["rule_hypothesis"])
            offset += 1
        intervals.append((min(starts), max(starts)+timedelta(minutes=5)))
    intervals.sort()
    if any(left[1] > right[0] for left, right in zip(intervals, intervals[1:])):
        raise ValueError("Overlapping runs cannot be evaluated independently")
    return matrix, labels, rules


def splits(labels, hold_handler):
    groups = np.array([r["split_group_id"] for r in labels])
    handlers = np.array([r["service"].split("-")[0] for r in labels])
    for run in sorted(set(groups)):
        for handler in HANDLERS if hold_handler else (None,):
            train, test = groups != run, groups == run
            if handler:
                train &= handlers != handler
                test &= handlers == handler
            if not test.any() or {labels[i]["label"] for i in np.flatnonzero(train)} != EXPECTED:
                raise ValueError("Need more complete rotations for all fault classes in training")
            yield np.flatnonzero(train), np.flatnonzero(test)


def metrics(y, guesses):
    issued = sum(p is not None for p in guesses)
    correct = sum(bool(a == b) for a, b in zip(y, guesses, strict=True))
    return dict(total=len(y), correct=correct, wrong=issued-correct, withheld=len(y)-issued,
                correct_fraction=correct/len(y), coverage=issued/len(y),
                accuracy_issued=correct/issued if issued else None,
                macro_f1=float(f1_score(y, [p or "withheld" for p in guesses],
                                        labels=sorted(EXPECTED), average="macro", zero_division=0)))


def evaluate(matrix, y, folds, profile, algorithm):
    from .compare_multisource import classifiers

    names = PROFILES[profile]
    x = matrix[:, [COLUMNS.index(name) for name in names]]
    predictions = [None] * len(y)
    for train, test in folds:
        model = classifiers()[algorithm].fit(x[train], y[train])
        lo, hi = x[train].min(axis=0), x[train].max(axis=0)
        for i, probs in zip(test, model.predict_proba(x[test]), strict=True):
            if predictions[i] is not None:
                raise ValueError("Repeated test case")
            score = float(probs.max())
            flags = outside_range(x[i], lo, hi, names)
            predictions[i] = dict(first=str(model.classes_[probs.argmax()]), score=score,
                                  outside_range=flags, issued=not flags and score >= MIN_SCORE)
    if None in predictions:
        raise ValueError("Missing test cases")
    return dict(raw=metrics(y, [p["first"] for p in predictions]),
                guarded=metrics(y, [p["first"] if p["issued"] else None for p in predictions]),
                cases=predictions)


def fit_offline(matrix, y, runs, profile):
    from .compare_multisource import classifiers

    names = PROFILES[profile]
    x = matrix[:, [COLUMNS.index(name) for name in names]]
    return dict(schema=VERSION, profile=profile, columns=names, runs=runs,
                model=classifiers()["forest"].fit(x, y),
                lower=x.min(axis=0), upper=x.max(axis=0), offline_only=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch", default="rotation_v1")
    batch = parser.parse_args().batch
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", batch):
        parser.error("Invalid batch name")
    base = f"diversity_batch_{batch}"
    matrix, labels, rules = audit(OUTPUT, base)
    y = np.array([r["label"] for r in labels])
    runs = list(dict.fromkeys(r["split_group_id"] for r in labels))
    report = dict(feature_version=VERSION, runs=runs, distribution=dict(Counter(y.tolist())),
                  rules=metrics(y, rules), labels=labels, rule_predictions=rules, comparisons={})
    print(f"Validated {len(labels)} rows, {len(runs)} groups. Rules: {report['rules']}", flush=True)
    candidates = [("full", name) for name in ("majority", "tree", "logistic", "forest")]
    candidates += [("request", "forest"), ("operational", "forest")]
    for mode in ("run", "run_and_handler"):
        folds = list(splits(labels, mode == "run_and_handler"))
        scores = report["comparisons"][mode] = {}
        for profile, algorithm in candidates:
            name = f"{algorithm}_{profile}"
            result = scores[name] = evaluate(matrix, y, folds, profile, algorithm)
            raw, guarded = result["raw"], result["guarded"]
            print(mode, name, raw["correct"], round(raw["macro_f1"], 4),
                  "guarded correct/wrong/withheld", guarded["correct"], guarded["wrong"], guarded["withheld"],
                  flush=True)
    (OUTPUT / f"{base}_evaluation.json").write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf8")
    # Fit offline candidates only after all out-of-fold predictions are saved.
    for profile in ("full", "operational"):
        bundle = fit_offline(matrix, y, runs, profile)
        joblib.dump(bundle, OUTPUT / f"{base}_offline_{profile}_forest.joblib")


if __name__ == "__main__":
    main()
