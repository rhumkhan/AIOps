"""Offline comparison with named fault targets and time blocks held out together."""

import json
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
from sklearn.impute import SimpleImputer

from api.request_features import EXTENDED_COLUMNS, EXTENDED_SCHEMA, MIN_SCORE, outside_range
from .compare_extra_signals import extra_columns
from .compare_multisource import OUT, classifiers
from .evaluate_aiops2025 import load_data
from .train_request_model import request_rows


def targets(record):
    return frozenset(v.strip() for name in ("service", "source", "destination")
                     if (v := record.get(name, "")) and v.strip())


def splits(days, services, *, hold_services=True):
    # Contiguous day blocks keep repeated measurements from one day together.
    if len(set(days)) < 3 or len(days) != len(services):
        raise ValueError("Expected aligned targets and at least three days")
    blocks = {day: i for i, chunk in enumerate(np.array_split(sorted(set(days)), 3)) for day in chunk}
    held = defaultdict(list)
    for i, group in enumerate(services):
        if group:
            held[blocks[days[i]], group if hold_services else frozenset()].append(i)
    for (block, group), test in held.items():
        train = [i for i, other in enumerate(services)
                 if blocks[days[i]] != block and group.isdisjoint(other)]
        if not train:
            raise ValueError("No independent training rows")
        yield train, test


def decision(row, score, low, high, names):
    if not np.isfinite(row).all():
        return "missing"
    if outside_range(row, low, high, names):
        return "outside_range"
    return "issued" if score >= MIN_SCORE else "low_score"


def summary(rows):
    counts = Counter(r["status"] for r in rows)
    issued = counts["issued"]
    correct = sum(r["correct"] for r in rows if r["status"] == "issued")
    return dict(total=len(rows), raw_correct=sum(r["correct"] for r in rows),
                unseen_class=sum(not r["class_in_training"] for r in rows),
                statuses=dict(counts), correct_issued=correct, wrong_issued=issued-correct,
                coverage=issued/len(rows), accuracy_issued=correct/issued if issued else None)


def evaluate(data, names, y, folds, keys, days, services):
    rows = []
    for train, test in folds:
        # Train-only imputation reproduces prior benchmarks. Missing test inputs
        # are always withheld, even if the imputed raw first choice is correct.
        imputer = SimpleImputer(strategy="median", keep_empty_features=True)
        x = imputer.fit_transform(data[train])
        model = classifiers()["forest"].fit(x, y[train])
        low, high = x.min(axis=0), x.max(axis=0)
        probs = model.predict_proba(imputer.transform(data[test]))
        for i, p in zip(test, probs, strict=True):
            prediction = str(model.classes_[p.argmax()])
            rows.append(dict(case=keys[i], day=days[i], targets=sorted(services[i]), truth=y[i],
                             class_in_training=y[i] in model.classes_, raw_first=prediction,
                             correct=bool(prediction == y[i]), score=float(p.max()),
                             status=decision(data[i], p.max(), low, high, names)))
    if not rows or len(set(r["case"] for r in rows)) != len(rows):
        raise ValueError("Expected distinct held-out cases")
    return {**summary(rows), "cases": rows,
            "by_class_availability": {
                label: summary(subset)
                for label, available in (("seen", True), ("unseen", False))
                if (subset := [r for r in rows if r["class_in_training"] == available])}}


def main():
    root = Path("ml/data/aiops2025")
    ids, days, columns, matrix, labels, digest = load_data(root, OUT)
    requests, pos = request_rows(columns, matrix, EXTENDED_SCHEMA)
    with (root/"groundtruth.jsonl").open(encoding="utf8") as source:
        lookup = {row["uuid"]: targets(row) for row in map(json.loads, filter(str.strip, source))}
    keys = [ids[i] for i in pos]
    services = [lookup[k] for k in keys]
    days, y = days[pos], labels["fault_type"][pos]
    folds = list(splits(days, services))
    time_only = list(splits(days, services, hold_services=False))
    report = dict(source="AgenticOpsEval AIOps Challenge 2025 (CC BY-NC 4.0)", digest=digest,
                  folds=len(folds), unnamed=sum(not g for g in services),
                  named_targets=len(set().union(*services)), min_score=MIN_SCORE)
    print(report, flush=True)
    for name in ("requests", "disk_pod_logs"):
        extra = extra_columns()[name]
        data = np.column_stack((requests, matrix[np.ix_(pos, [columns.index(k) for k in extra])]))
        for suffix, split in (("_date_only", time_only), ("", folds)):
            stats = evaluate(data, [*EXTENDED_COLUMNS, *extra], y, split, keys, days, services)
            report[name+suffix] = stats
            print(name+suffix, summary(stats["cases"]), flush=True)
    expected = {key for key, group in zip(keys, services, strict=True) if group}
    for stats in (s for s in report.values() if isinstance(s, dict)):
        if {r["case"] for r in stats["cases"]} != expected:
            raise ValueError("Mismatched evaluation cohort")
    (OUT/"service_transfer.json").write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf8")


if __name__ == "__main__":
    main()
