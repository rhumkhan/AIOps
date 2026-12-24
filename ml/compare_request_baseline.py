"""Paired, offline comparison of incident-only and pre-incident request features."""

import argparse
import csv
import json
from collections import Counter
from datetime import timedelta

import joblib
import numpy as np

from api.request_features import (
    BASELINE_COLUMNS, BASELINE_MINUTES, BASELINE_SCHEMA, EXTENDED_METRICS,
    EXTENDED_SCHEMA, FRACTIONS, GUARD_MINUTES, MINUTES, NO_RESPONSE_COLUMNS, NO_RESPONSE_SCHEMA,
    baseline_vector, summarize, vector,
)
from .evaluate_aiops2025 import load_data
from .extract_aiops2025_features import _utc
from .extract_request_minutes import CACHE, ROOT, checksum
from .inspect_aiops2025 import _load_ground_truth
from .request_baseline_report import render
from .train_request_model import APM_NAMES, evaluate, request_rows

OUTPUT = CACHE.parent
MINUTE = timedelta(minutes=1)


def minutes_for(day):
    data = json.loads((CACHE / f"{day}.json").read_text())
    if data["archive_md5"] != checksum(day):
        raise ValueError(f"Refresh APM cache for {day}")
    timeline = {}
    for row in data["rows"]:
        when = _utc(row["time"])
        if when in timeline:
            raise ValueError(f"Duplicate minute {when}")
        timeline[when] = {
            key: row[name] / (100 if key in FRACTIONS else 1)
            for key, name in APM_NAMES.items()
        }
    return timeline


def paired_rows(ids, days, columns, matrix):
    original, positions = request_rows(columns, matrix, EXTENDED_SCHEMA)
    old = dict(zip(positions, original, strict=True))
    truth = {r["case_id"]: r for r in _load_ground_truth(ROOT / "groundtruth.jsonl")}
    cache = {day: minutes_for(day) for day in set(days)}
    latest_end = None
    selected, features, skipped = [], [], Counter()
    for i, case_id in enumerate(ids):
        case = truth[case_id]
        start = _utc(case["start_time_utc"])
        reference_start = start - MINUTE * (BASELINE_MINUTES + GUARD_MINUTES)
        # Use only previous fault intervals to screen the reference period.
        previous = latest_end
        latest_end = max(latest_end or start, _utc(case["end_time_utc"]))
        if i not in old:
            skipped["incomplete_incident"] += 1
            continue
        if previous is not None and previous > reference_start:
            skipped["overlapping_previous_fault"] += 1
            continue
        timeline = cache[days[i]]
        # Each benchmark timestamp is minute-aligned. Select the first sample
        # at or after the boundary, matching the original half-open windows.
        first = start.replace(second=0, microsecond=0)
        if first < start:
            first += MINUTE
        try:
            before = [timeline[first - MINUTE * j] for j in
                      range(BASELINE_MINUTES + GUARD_MINUTES, GUARD_MINUTES, -1)]
            during = [timeline[first + MINUTE * j] for j in range(MINUTES)]
        except KeyError:
            skipped["missing_minute"] += 1
            continue
        rebuilt = vector({key: summarize([r[key] for r in during]) for key in EXTENDED_METRICS})
        if not np.allclose(rebuilt, old[i], rtol=1e-7, atol=1e-10):
            raise ValueError(f"Incident samples do not match original v2 features for {case_id}")
        try:
            features.append(baseline_vector(before, during))
        except ValueError:
            skipped["invalid_readings"] += 1
            continue
        selected.append(i)
    if not selected:
        raise ValueError("No complete paired cases")
    return selected, np.array([old[i] for i in selected]), np.array(features), dict(skipped)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--without-response", action="store_true",
                        help="Compare the 48 baseline inputs with the same inputs minus response rate")
    args = parser.parse_args()
    ids, days, columns, matrix, targets, digest = load_data(ROOT, OUTPUT)
    indices, old, new, excluded = paired_rows(ids, days, columns, matrix)
    y = targets["fault_type"][indices]
    groups = days[indices]
    print(len(indices), "paired cases across", len(set(groups)), "days. Excluded", excluded)
    if args.without_response:
        original, pred_old, keep_old, _ = evaluate(
            BASELINE_SCHEMA, new, y, groups, len(ids), digest, columns=BASELINE_COLUMNS)
        schema, names = NO_RESPONSE_SCHEMA, NO_RESPONSE_COLUMNS
        new = new[:, [BASELINE_COLUMNS.index(name) for name in names]]
        stem, artifact = "request_response_ablation", "request_no_response_offline.joblib"
        old_key, new_key = "baseline", "without_response"
    else:
        original, pred_old, keep_old, _ = evaluate(EXTENDED_SCHEMA, old, y, groups, len(ids), digest)
        schema, names = BASELINE_SCHEMA, BASELINE_COLUMNS
        stem, artifact = "request_baseline_comparison", "request_baseline_offline.joblib"
        old_key, new_key = "v2", "baseline"
    candidate, pred, keep, estimator = evaluate(
        schema, new, y, groups, len(ids), digest, columns=names,
    )
    gains = int(((pred == y) & (pred_old != y)).sum())
    losses = int(((pred != y) & (pred_old == y)).sum())
    report = {"excluded": excluded, "reference_minutes": BASELINE_MINUTES,
              "gap_minutes": GUARD_MINUTES, "original": original, "candidate": candidate,
              "corrected": gains, "regressed": losses}
    for result in (original, candidate):
        print(result["schema"], "suggestions", result["accepted"], "correct", result["accepted_correct"])
    print("Corrected", gains, "regressed", losses)
    (OUTPUT / f"{stem}.json").write_text(
        json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf8")
    with (OUTPUT / f"{stem}.csv").open("w", newline="", encoding="utf8") as dest:
        writer = csv.writer(dest)
        writer.writerow(("case_id", "day", "truth", old_key, old_key+"_accepted", new_key, new_key+"_accepted"))
        writer.writerows(zip((ids[i] for i in indices), groups, y, pred_old, keep_old, pred, keep, strict=True))
    # Research artifact only. Keep it outside the API's model mount.
    model = estimator.set_params(n_jobs=1).fit(new, y)
    bundle = {"schema": schema, "columns": names, "model": model,
              "lower": new.min(axis=0), "upper": new.max(axis=0), "groundtruth_sha256": digest,
              "sklearn": candidate["sklearn"], "license": candidate["license"], "source": candidate["source"],
              "reference_minutes": BASELINE_MINUTES, "gap_minutes": GUARD_MINUTES, "minutes": MINUTES}
    path = OUTPUT / artifact
    joblib.dump(bundle, path.with_suffix(".tmp"), compress=3)
    path.with_suffix(".tmp").replace(path)
    if not args.without_response:
        render(OUTPUT)


if __name__ == "__main__":
    main()
