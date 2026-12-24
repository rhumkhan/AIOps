"""Extract leakage-aware numeric features for one AIOps2025 archive date.

The benchmark is kept offline and separate from the operational AIOps database.
Case labels and identifiers are written to a metadata CSV; numeric feature rows
are written separately and contain a case_id join key that must not be used as
a model input.
"""

from __future__ import annotations

import argparse
import hashlib
from bisect import bisect_right
import csv
import math
import re
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.parquet as pq
except ImportError as exc:  # pragma: no cover - runtime dependency message
    raise SystemExit("Install the benchmark requirements first: pip install -r ml/benchmark-requirements.txt") from exc

if __package__:
    from .inspect_aiops2025 import _load_ground_truth
else:
    from inspect_aiops2025 import _load_ground_truth

FEATURE_WINDOW_SECONDS = 300
FEATURE_SCHEMA_VERSION = "aiops2025_numeric_v2"


def _utc(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def _iso_millisecond(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


def _case_range(case: dict[str, Any]) -> tuple[str, str, int, int]:
    start = _utc(case["start_time_utc"])
    # Fixed early-diagnosis horizon: never use the annotated fault end time to
    # choose model inputs, since that end is not known when an incident opens.
    end = start + timedelta(seconds=FEATURE_WINDOW_SECONDS)
    return (
        _iso_millisecond(start),
        _iso_millisecond(end),
        int(start.timestamp() * 1000),
        int(end.timestamp() * 1000),
    )


def _numeric_columns(schema: pa.Schema, time_column: str) -> list[str]:
    names = []
    for field in schema:
        if field.name == time_column:
            continue
        if pa.types.is_integer(field.type) or pa.types.is_floating(field.type):
            names.append(field.name)
    return names


def _safe_name(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "_", value).strip("_").lower()


def _digest(path: Path, algorithm: str) -> str:
    digest = hashlib.new(algorithm)
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _expected_archive_md5(checksum_file: Path, archive_name: str) -> str | None:
    if not checksum_file.is_file():
        return None
    for line in checksum_file.read_text(encoding="utf-8").splitlines():
        parts = line.strip().split()
        if len(parts) == 2 and parts[1].lstrip("*") == archive_name:
            return parts[0].lower()
    return None


def _metric_bucket(path: Path, metric_root: Path) -> str:
    parts = path.relative_to(metric_root).parts
    if len(parts) > 1:
        return _safe_name("_".join(parts[:-1]))
    return "root"


def _append_metric_values(
    grouped: dict[str, list[tuple[str, float]]],
    key: str,
    timestamps: list[str],
    values: list[Any],
) -> None:
    finite = [
        (timestamp, float(value))
        for timestamp, value in zip(timestamps, values)
        if value is not None and math.isfinite(float(value))
    ]
    if finite:
        grouped[key].extend(finite)


def _summarize_metric_points(points: list[tuple[str, float]]) -> dict[str, float]:
    points.sort(key=lambda point: point[0])
    values = [value for _, value in points]
    # Avoid taking first/last from arbitrary objects when many series share
    # one timestamp: use the cross-object mean at each timestamp instead.
    by_timestamp: dict[str, list[float]] = defaultdict(list)
    for timestamp, value in points:
        by_timestamp[timestamp].append(value)
    timeline = [statistics.fmean(group) for _, group in sorted(by_timestamp.items())]
    first, last = timeline[0], timeline[-1]
    result = {
        "count": float(len(values)),
        "mean": statistics.fmean(values),
        "min": min(values),
        "max": max(values),
        "stddev": statistics.pstdev(values),
        "first": first,
        "last": last,
        "delta": last - first,
    }
    return result


def _filter_iso_time(table: pa.Table, column: str, start: str, end: str) -> pa.Table:
    values = table[column]
    mask = pc.and_(pc.greater_equal(values, pa.scalar(start)), pc.less(values, pa.scalar(end)))
    return table.filter(mask)


def _metric_features(metric_root: Path, cases: list[dict[str, Any]]) -> list[dict[str, float]]:
    rows = [defaultdict(list) for _ in cases]
    case_ranges = [_case_range(case)[:2] for case in cases]

    for path in sorted(metric_root.rglob("*.parquet")):
        schema = pq.read_schema(path)
        time_column = "time" if "time" in schema.names else "@timestamp" if "@timestamp" in schema.names else None
        if time_column is None:
            continue
        numeric = _numeric_columns(schema, time_column)
        if not numeric:
            continue
        table = pq.read_table(path, columns=[time_column, *numeric])
        bucket = _metric_bucket(path, metric_root)
        for index, (start, end) in enumerate(case_ranges):
            selected = _filter_iso_time(table, time_column, start, end)
            if selected.num_rows == 0:
                continue
            timestamps = selected[time_column].to_pylist()
            for name in numeric:
                key = f"metrics.{bucket}.{_safe_name(name)}"
                _append_metric_values(rows[index], key, timestamps, selected[name].to_pylist())

    output: list[dict[str, float]] = []
    for grouped in rows:
        features: dict[str, float] = {
            "metrics.numeric_samples": float(sum(len(points) for points in grouped.values())),
            "metrics.distinct_series": float(len(grouped)),
        }
        for key, points in grouped.items():
            for stat, value in _summarize_metric_points(points).items():
                features[f"{key}.{stat}"] = value
        output.append(features)
    return output


def _log_features(log_root: Path, cases: list[dict[str, Any]]) -> list[dict[str, float]]:
    counts = [0 for _ in cases]
    case_ranges = [_case_range(case)[:2] for case in cases]
    for path in sorted(log_root.rglob("*.parquet")):
        schema = pq.read_schema(path)
        time_column = "@timestamp" if "@timestamp" in schema.names else "time" if "time" in schema.names else None
        if time_column is None:
            continue
        table = pq.read_table(path, columns=[time_column])
        for index, (start, end) in enumerate(case_ranges):
            counts[index] += _filter_iso_time(table, time_column, start, end).num_rows
    return [{"logs.record_count": float(count)} for count in counts]


def _trace_features(trace_root: Path, cases: list[dict[str, Any]]) -> list[dict[str, float]]:
    span_counts = [0] * len(cases)
    nonzero_counts = [0] * len(cases)
    trace_ids = [set() for _ in cases]
    durations_by_case = [[] for _ in cases]
    case_ranges = [_case_range(case) for case in cases]
    ordered_cases = sorted(range(len(case_ranges)), key=lambda index: case_ranges[index][2])
    ordered_starts = [case_ranges[index][2] for index in ordered_cases]
    required = ("startTimeMillis", "duration", "traceID", "tags")

    for path in sorted(trace_root.rglob("*.parquet")):
        schema = pq.read_schema(path)
        if any(name not in schema.names for name in required):
            continue
        parquet = pq.ParquetFile(path)
        for batch in parquet.iter_batches(batch_size=8192, columns=list(required)):
            starts = batch.column(batch.schema.get_field_index("startTimeMillis"))
            non_null_starts = pc.drop_null(starts)
            if len(non_null_starts) == 0:
                continue
            batch_min = int(pc.min(non_null_starts).as_py())
            batch_max = int(pc.max(non_null_starts).as_py())
            first_candidate = bisect_right(ordered_starts, batch_min - FEATURE_WINDOW_SECONDS * 1000)
            for position in range(first_candidate, len(ordered_cases)):
                index = ordered_cases[position]
                _, _, start_ms, end_ms = case_ranges[index]
                if start_ms > batch_max:
                    break
                if end_ms <= batch_min:
                    continue
                mask = pc.and_(pc.greater_equal(starts, pa.scalar(start_ms)), pc.less(starts, pa.scalar(end_ms)))
                selected = batch.filter(mask)
                if selected.num_rows == 0:
                    continue
                # Reduce nested tags in Arrow without materializing their text in Python.
                tags = selected.column("tags")
                flat = pc.list_flatten(tags)
                status = pc.equal(flat.field("key"), "status.code")
                codes = pc.filter(flat.field("value"), status)
                parents = pc.filter(pc.list_parent_indices(tags), status)
                nonzero = pc.match_substring_regex(codes, r"^[1-9][0-9]*(\.0+)?$")
                nonzero_counts[index] += pc.count_distinct(pc.filter(parents, nonzero)).as_py()
                span_counts[index] += selected.num_rows
                trace_ids[index].update(pc.drop_null(selected.column("traceID")).to_pylist())
                durations_by_case[index].extend(pc.drop_null(selected.column("duration")).to_pylist())

    features = []
    for index, durations in enumerate(durations_by_case):
        features.append({
            "traces.span_count": float(span_counts[index]),
            "traces.trace_count": float(len(trace_ids[index])),
            "traces.nonzero_status_span_count": float(nonzero_counts[index]) if span_counts[index] else math.nan,
            "traces.duration_mean_us": statistics.fmean(durations) if durations else math.nan,
            "traces.duration_max_us": max(durations) if durations else math.nan,
            "traces.duration_stddev_us": statistics.pstdev(durations) if durations else math.nan,
        })
    return features


def _write_csv(path: Path, rows: list[dict[str, Any]], preferred: list[str] | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = preferred or sorted({key for row in rows for key in row})
    with path.open("w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=fields, extrasaction="raise")
        writer.writeheader()
        writer.writerows(rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset-root", type=Path, default=Path("ml/data/aiops2025"))
    parser.add_argument("--archive-date", required=True, help="CST archive date, e.g. 2025-06-19")
    parser.add_argument("--archive-dir", type=Path, help="Extracted day folder; defaults to <dataset-root>/sample/<date>")
    parser.add_argument("--output-dir", type=Path, default=Path("ml/outputs"))
    args = parser.parse_args(argv)

    try:
        datetime.strptime(args.archive_date, "%Y-%m-%d")
    except ValueError:
        parser.error("--archive-date must use YYYY-MM-DD")

    dataset_root = args.dataset_root.resolve()
    archive_dir = (args.archive_dir or dataset_root / "sample" / args.archive_date).resolve()
    required_dirs = [archive_dir / name for name in ("metric-parquet", "log-parquet", "trace-parquet")]
    missing = [str(path) for path in required_dirs if not path.is_dir()]
    if missing:
        parser.error(f"Missing extracted modality directories: {', '.join(missing)}")

    try:
        all_cases = _load_ground_truth(dataset_root / "groundtruth.jsonl")
    except (OSError, ValueError) as exc:
        print(f"Could not load ground truth: {exc}", file=sys.stderr)
        return 2

    groundtruth_path = dataset_root / "groundtruth.jsonl"
    groundtruth_sha256 = _digest(groundtruth_path, "sha256")
    archive_name = f"{args.archive_date}.tar.gz"
    archive_path = dataset_root / archive_name
    archive_md5 = _digest(archive_path, "md5") if archive_path.is_file() else ""
    expected_md5 = _expected_archive_md5(dataset_root / "checksums.md5", archive_name)
    if archive_md5 and expected_md5 and archive_md5 != expected_md5:
        print(
            f"Archive checksum mismatch for {archive_name}: expected {expected_md5}, got {archive_md5}",
            file=sys.stderr,
        )
        return 2

    cases = [
        row for row in all_cases
        if row["archive_dates_cst"] == args.archive_date
    ]
    if not cases:
        print(f"No cases map exclusively to archive date {args.archive_date}", file=sys.stderr)
        return 2

    metric_rows = _metric_features(archive_dir / "metric-parquet", cases)
    log_rows = _log_features(archive_dir / "log-parquet", cases)
    trace_rows = _trace_features(archive_dir / "trace-parquet", cases)

    feature_rows: list[dict[str, Any]] = []
    metadata_rows: list[dict[str, Any]] = []
    for case, metric, log, trace in zip(cases, metric_rows, log_rows, trace_rows):
        feature = {"case_id": case["case_id"], **metric, **log, **trace}
        feature["coverage.metrics_present"] = float(metric["metrics.numeric_samples"] > 0)
        feature["coverage.logs_present"] = float(log["logs.record_count"] > 0)
        feature["coverage.traces_present"] = float(trace["traces.span_count"] > 0)
        feature_rows.append(feature)
        metadata_rows.append({
            "case_id": case["case_id"],
            "fault_type": case["fault_type"],
            "fault_category": case["fault_category"],
            "instance_type": case["instance_type"],
            "service": case["service"],
            "start_time_utc": case["start_time_utc"],
            "end_time_utc": case["end_time_utc"],
            "feature_window_start_utc": case["start_time_utc"],
            "feature_window_end_utc": _iso_millisecond(
                _utc(case["start_time_utc"]) + timedelta(seconds=FEATURE_WINDOW_SECONDS)
            ),
            "feature_window_seconds": FEATURE_WINDOW_SECONDS,
            "archive_date_cst": args.archive_date,
            "dataset_name": "AIOps Challenge 2025",
            "dataset_license": "CC BY-NC 4.0",
            "archive_md5": archive_md5,
            "groundtruth_sha256": groundtruth_sha256,
            "feature_schema_version": FEATURE_SCHEMA_VERSION,
            "metric_sample_count": metric["metrics.numeric_samples"],
            "log_record_count": log["logs.record_count"],
            "trace_span_count": trace["traces.span_count"],
            "has_metrics": int(feature["coverage.metrics_present"]),
            "has_logs": int(feature["coverage.logs_present"]),
            "has_traces": int(feature["coverage.traces_present"]),
        })

    output_dir = args.output_dir.resolve()
    feature_path = output_dir / f"aiops2025_features_{args.archive_date}.csv"
    metadata_path = output_dir / f"aiops2025_metadata_{args.archive_date}.csv"
    _write_csv(feature_path, feature_rows)
    _write_csv(metadata_path, metadata_rows)

    print(f"Cases extracted: {len(cases)} from {archive_dir}")
    print(f"Numeric feature columns: {len(set().union(*feature_rows)) - 1}")
    print(f"Cases with metrics/logs/traces: {sum(r['has_metrics'] for r in metadata_rows)}/{sum(r['has_logs'] for r in metadata_rows)}/{sum(r['has_traces'] for r in metadata_rows)}")
    print(f"Metadata labels: {dict(sorted(Counter(row['fault_type'] for row in metadata_rows).items()))}")
    print(f"Feature file: {feature_path}")
    print(f"Metadata file: {metadata_path}")
    print(f"Ground-truth SHA-256: {groundtruth_sha256}")
    print(f"Archive MD5: {archive_md5 or 'not available (archive file not found)'}")
    print("Use only numeric columns from the feature file as model inputs; case_id is a join key.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
