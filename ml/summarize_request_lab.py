"""Compare paired experiments using saved reports, without merging lab databases."""

import argparse
import json
from collections import Counter
from pathlib import Path
from statistics import median
from uuid import UUID


OUTPUT = Path(__file__).resolve().parent / "outputs"


def summarize(reports):
    """Keep every injection in the denominator, including missed detections."""
    runs = set()
    hashes = {}
    models = {name: [] for name in ("v2", "baseline", "without_response")}
    evidence = Counter()
    delays, recovery = [], []
    for report in reports:
        run = report["run_id"]
        rows = report["results"]
        if run in runs:
            raise ValueError(f"Duplicate run {run}")
        runs.add(run)
        if (len(rows) != 2 or len({r["label_id"] for r in rows}) != 2
                or len({r["service"] for r in rows}) != 2
                or {r["fault_type"] for r in rows} != {"network delay", "code error"}):
            raise ValueError(f"Expected two distinct labeled request injections for {run}")
        for row in rows:
            if not 150 <= row.get("injection_seconds", 0) <= 165:
                raise ValueError(f"Missing or invalid injection duration. Re-evaluate {run}.")
            if not 0 < row.get("max_poll_gap_seconds", 0) <= 15:
                raise ValueError(f"Missing or invalid polling history. Re-evaluate {run}.")
            if row["detection_seconds"] is not None:
                delays.append(row["detection_seconds"])
            if row["resolution_after_removal_seconds"] is not None:
                recovery.append(row["resolution_after_removal_seconds"])
            evidence[row.get("request_evidence", {}).get("status", "unavailable")] += 1
            for key in models:
                decision = row if key == "v2" else row[key]
                digest = row["local_model_sha256"] if key == "v2" else report[key]["model_sha256"]
                if not digest or hashes.setdefault(key, digest) != digest:
                    raise ValueError(f"Different model versions for {key} in {run}")
                models[key].append(decision)

    if not runs:
        raise ValueError("No reports to summarize")
    result = {
        "runs": sorted(runs), "injections": len(models["v2"]),
        "detected": len(delays), "resolved": len(recovery),
        "median_detection_seconds": median(delays) if delays else None,
        "median_resolution_after_removal_seconds": median(recovery) if recovery else None,
        "request_evidence": dict(evidence), "models": {},
    }
    for key, rows in models.items():
        outcomes = Counter(r["outcome"] for r in rows)
        statuses = Counter(r["model_output"]["status"] for r in rows)
        ranked = outcomes["correct"] + outcomes["incorrect"]
        outside = Counter(feature for r in rows if r["model_output"]["status"] == "outside_training_range"
                          for feature in r["model_output"]["features"])
        result["models"][key] = {
            "model_sha256": hashes[key], "outcomes": dict(outcomes), "statuses": dict(statuses),
            "coverage": ranked / len(rows),
            "accuracy_when_ranked": outcomes["correct"] / ranked if ranked else None,
            "outside_training_range_counts": dict(outside.most_common()),
        }
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", nargs="+", type=UUID)
    args = parser.parse_args()
    reports = []
    for run in args.runs:
        path = OUTPUT / f"request_lab_{run}_ablation.json"
        report = json.loads(path.read_text(encoding="utf8"))
        if report["run_id"] != str(run):
            raise ValueError(f"Report does not match {run}")
        reports.append(report)
    print(json.dumps(summarize(reports), indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
