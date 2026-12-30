"""Compare raw and sigmoid-calibrated class probabilities on held-out lab runs."""

import json
from contextlib import closing

import numpy as np
import psycopg2
from psycopg2.extras import RealDictCursor
from sklearn.calibration import CalibratedClassifierCV

from api.run_local import local_database_url
from .train_diversity_model import audit, splits
from .train_selective_diagnosis import (
    HEALTHY, OUTPUT, SCHEMA, SUPPORTED, UNKNOWN, apply_checks, dataset, fit, search_replay, training_rows,
)

CLASSES = sorted({HEALTHY, UNKNOWN, *SUPPORTED})


def inner_folds(groups, targets):
    """Each calibration example comes from a forest that never saw its run."""
    groups = np.asarray(groups)
    unique = list(dict.fromkeys(groups.tolist()))
    if len(unique) < 3 or len(groups) != len(targets):
        raise ValueError("Need aligned observations from at least three training runs")
    folds = []
    for block in np.array_split(unique, 3):
        mask = np.isin(groups, block)
        train, valid = np.flatnonzero(~mask), np.flatnonzero(mask)
        if {targets[i] for i in train} != set(CLASSES):
            raise ValueError("Missing training class in inner fold")
        folds.append((train, valid))
    return folds


def candidates(pairs, labels, indices):
    truth = [r["label"] for r in labels]
    raw = fit(pairs, truth, indices)
    x, y = training_rows(pairs, truth, indices)
    groups = np.repeat([labels[i]["split_group_id"] for i in indices], 2)
    # ensemble=False fits the final forest on exactly the same rows as the
    # reference, with sigmoid parameters learned from held-out scores only.
    calibrated = CalibratedClassifierCV(
        raw["model"], method="sigmoid", cv=inner_folds(groups, y), ensemble=False, n_jobs=1
    ).fit(x, y)
    if any(list(m.classes_) != CLASSES for m in (calibrated, raw["model"])):
        raise ValueError("Unexpected classifier label order")
    return {"raw": raw, "sigmoid": dict(raw, model=calibrated)}


def summarize(rows, key):
    """Multiclass proper scores use all rows before thresholds and range checks."""
    p = np.array([r[key]["probabilities"] for r in rows])
    if (p.shape != (len(rows), len(CLASSES)) or not len(rows) or not np.isfinite(p).all()
            or (p < 0).any() or (p > 1).any() or not np.allclose(p.sum(axis=1), 1)):
        raise ValueError("Invalid probability matrix")
    target = np.array([CLASSES.index(r["truth"]) for r in rows])
    correct = p.argmax(axis=1) == target
    confidence = p.max(axis=1)
    bins = []
    for i in range(10):
        selected = np.minimum((confidence * 10).astype(int), 9) == i
        if selected.any():
            bins.append(dict(lower=i/10, count=int(selected.sum()),
                             confidence=float(confidence[selected].mean()),
                             accuracy=float(correct[selected].mean())))
    issued = [r for r in rows if r[key]["cause"] is not None]
    return dict(count=len(rows), top_correct=int(correct.sum()),
                brier=float(np.square(p - np.eye(len(CLASSES))[target]).sum(axis=1).mean()),
                log_loss=float(-np.log(np.maximum(p[np.arange(len(rows)), target], 1e-15)).mean()),
                ece=sum(b["count"]*abs(b["confidence"]-b["accuracy"]) for b in bins)/len(rows),
                bins=bins, correct_causes=sum(r[key]["cause"] == r["truth"] for r in issued),
                wrong_causes=sum(r[key]["cause"] != r["truth"] for r in issued),
                false_healthy=sum(r[key]["decision"] == HEALTHY and r["truth"] != HEALTHY for r in rows),
                withheld=sum(r[key]["decision"] == UNKNOWN for r in rows))


def compare(pairs, labels):
    truth = [r["label"] for r in labels]
    results = [None] * (2*len(labels))
    for train, test in splits(labels, hold_handler=True):
        models = candidates(pairs, labels, train)
        x, y = training_rows(pairs, truth, test)
        probabilities = {k: b["model"].predict_proba(x) for k, b in models.items()}
        for j, target in enumerate(y):
            i = int(test[j//2])
            pos = 2*i + j%2
            if results[pos] is not None:
                raise ValueError("Repeated test observation")
            row = dict(run=labels[i]["split_group_id"], service=labels[i]["service"], truth=target)
            for name, bundle in models.items():
                p = probabilities[name][j]
                row[name] = dict(apply_checks(bundle, x[j], p), probabilities=p.tolist())
            results[pos] = row
    if None in results:
        raise ValueError("Missing held-out observations")
    return results


def main():
    _, labels, _ = audit(OUTPUT, "diversity_batch_rotation_v1")
    with closing(psycopg2.connect(local_database_url())) as db:
        db.set_session(readonly=True, autocommit=True)
        with db.cursor(cursor_factory=RealDictCursor) as cur:
            pairs = dataset(cur, labels)
        print("Loaded", len(pairs), "paired cases", flush=True)
        rows = compare(pairs, labels)
        models = candidates(pairs, labels, np.arange(len(labels)))
        search, metrics = {}, {}
        for name, bundle in models.items():
            metrics[name] = summarize(rows, name)
            bundle["runs"] = sorted({r["split_group_id"] for r in labels})
            with db.cursor(cursor_factory=RealDictCursor) as cur:
                search[name] = search_replay(cur, bundle)
            print(name, {k: v for k, v in metrics[name].items() if k != "bins"})
            print([(r["truth"], r["decision"]) for r in search[name]])
    report = dict(schema=SCHEMA, classes=CLASSES, method="grouped_sigmoid_v1",
                  metrics=metrics, search=search, cases=rows)
    (OUTPUT/f"{SCHEMA}_calibration.json").write_text(json.dumps(report, indent=2, allow_nan=False),
                                                     encoding="utf8")


if __name__ == "__main__":
    main()
