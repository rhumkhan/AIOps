"""Exploratory paired benchmark for hard faults. No live model export."""

import json
from pathlib import Path

import numpy as np
from sklearn.impute import SimpleImputer
from sklearn.model_selection import cross_val_predict, LeaveOneGroupOut
from sklearn.pipeline import make_pipeline

from api.request_features import EXTENDED_COLUMNS, EXTENDED_SCHEMA
from .compare_multisource import OUT, classifiers
from .evaluate_aiops2025 import load_data, scores
from .train_request_model import request_rows


def extra_columns():
    disk = "metrics.infra_infra_node.node_filesystem_usage_rate"
    pod = "metrics.infra_infra_pod.pod_processes"
    errors = "metrics.apm_pod.server_error_ratio"
    stats = ("min", "max", "mean", "stddev", "delta")
    return {"requests": [], "disk": [f"{disk}.{s}" for s in stats],
            "disk_pod_logs": [f"{k}.{s}" for k in (disk, pod, errors) for s in stats]
                             + ["logs.record_count"]}


def main():
    ids, days, columns, matrix, labels, digest = load_data(Path("ml/data/aiops2025"), OUT)
    x, pos = request_rows(columns, matrix, EXTENDED_SCHEMA)
    y, groups = labels["fault_type"][pos], days[pos]
    variants = extra_columns()
    report = dict(groundtruth_sha256=digest, days=len(set(groups)), total=len(pos),
                  source="AgenticOpsEval AIOps Challenge 2025 (CC BY-NC 4.0)")
    for name, extra in variants.items():
        additional = matrix[np.ix_(pos, [columns.index(k) for k in extra])]
        features = np.column_stack((x, additional))
        # Fit imputation only on training days. All variants retain the same rows.
        estimator = make_pipeline(SimpleImputer(strategy="median", keep_empty_features=True),
                                  classifiers()["forest"])
        pred = cross_val_predict(estimator, features, y, groups=groups, cv=LeaveOneGroupOut())
        result = scores(y, pred)
        result["columns"] = [*EXTENDED_COLUMNS, *extra]
        result["missing"] = {k: int(np.isnan(v).sum()) for k, v in zip(extra, additional.T)}
        result["cases"] = [dict(case=ids[i], day=days[i], truth=t, predicted=p)
                           for i, t, p in zip(pos, y, pred, strict=True)]
        report[name] = result
        print(name, result["accuracy"], result["macro_f1"], flush=True)
        for label in ("node disk fill", "jvm exception", "pod kill"):
            print(label, int(((y == label) & (pred == label)).sum()), "of", int((y == label).sum()),
                  "false positives", int(((y != label) & (pred == label)).sum()), flush=True)
    (OUT / "extra_signals.json").write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf8")


if __name__ == "__main__":
    main()
