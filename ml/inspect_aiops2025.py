"""Audit AIOps2025 ground-truth metadata before reading its large Parquet files."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

UTC_PLUS_8 = timezone(timedelta(hours=8))
REQUIRED_FIELDS = {
    "uuid",
    "fault_category",
    "fault_type",
    "instance_type",
    "start_time",
    "end_time",
    "key_observations",
}
MODALITIES = {"metric", "log", "trace"}


def _parse_time(value: Any, field: str, case_id: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Case {case_id}: {field} must be a non-empty timestamp string")
    normalized = value.strip().replace("Z", "+00:00")
    try:
        timestamp = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"Case {case_id}: invalid {field} timestamp {value!r}") from exc
    if timestamp.tzinfo is None:
        raise ValueError(f"Case {case_id}: {field} must include a timezone")
    return timestamp.astimezone(timezone.utc)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _load_ground_truth(path: Path) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    with path.open("r", encoding="utf-8") as source:
        for line_number, line in enumerate(source, start=1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON on {path.name}:{line_number}: {exc}") from exc
            if not isinstance(record, dict):
                raise ValueError(f"Expected a JSON object on {path.name}:{line_number}")
            missing = REQUIRED_FIELDS - record.keys()
            if missing:
                raise ValueError(
                    f"Case on {path.name}:{line_number} is missing fields: {sorted(missing)}"
                )

            case_id = record["uuid"]
            if not isinstance(case_id, str) or not case_id.strip():
                raise ValueError(f"Case on {path.name}:{line_number} has an invalid uuid")
            case_id = case_id.strip()
            if case_id in seen_ids:
                raise ValueError(f"Duplicate case uuid: {case_id}")
            seen_ids.add(case_id)

            fault_type = record["fault_type"]
            category = record["fault_category"]
            scope = record["instance_type"]
            if not all(isinstance(value, str) and value.strip() for value in (fault_type, category, scope)):
                raise ValueError(f"Case {case_id}: category, fault_type, and instance_type are required")

            start = _parse_time(record["start_time"], "start_time", case_id)
            end = _parse_time(record["end_time"], "end_time", case_id)
            if end < start:
                raise ValueError(f"Case {case_id}: end_time precedes start_time")

            observations = record["key_observations"]
            if not isinstance(observations, list):
                raise ValueError(f"Case {case_id}: key_observations must be a list")
            modalities = set()
            for observation in observations:
                if isinstance(observation, dict) and observation.get("type") in MODALITIES:
                    modalities.add(observation["type"])

            # The archive date follows Beijing time in its filename. Event
            # timestamps in the labels and telemetry remain UTC.
            start_archive_date = start.astimezone(UTC_PLUS_8).date()
            end_archive_date = end.astimezone(UTC_PLUS_8).date()
            archive_dates = []
            current_date = start_archive_date
            while current_date <= end_archive_date:
                archive_dates.append(current_date.isoformat())
                current_date += timedelta(days=1)
            cases.append({
                "case_id": case_id,
                "fault_category": category.strip(),
                "fault_type": fault_type.strip(),
                "instance_type": scope.strip(),
                "service": str(record.get("service") or ""),
                "start_time_utc": start.isoformat().replace("+00:00", "Z"),
                "end_time_utc": end.isoformat().replace("+00:00", "Z"),
                "duration_seconds": (end - start).total_seconds(),
                "archive_dates_cst": ",".join(archive_dates),
                "modalities_with_key_observations": ",".join(sorted(modalities)),
                "has_metric_evidence": "metric" in modalities,
                "has_log_evidence": "log" in modalities,
                "has_trace_evidence": "trace" in modalities,
            })

    if not cases:
        raise ValueError(f"No cases found in {path}")
    return cases


def _print_summary(cases: list[dict[str, Any]], ground_truth_path: Path) -> None:
    print(f"Ground-truth file: {ground_truth_path}")
    print(f"SHA-256: {_sha256(ground_truth_path)}")
    print(f"Cases: {len(cases)}")

    print("\nFault types:")
    for label, count in sorted(Counter(row["fault_type"] for row in cases).items()):
        print(f"  {label}: {count}")

    print("\nFault categories:")
    for label, count in sorted(Counter(row["fault_category"] for row in cases).items()):
        print(f"  {label}: {count}")

    print("\nInjection scope:")
    for label, count in sorted(Counter(row["instance_type"] for row in cases).items()):
        print(f"  {label}: {count}")

    print("\nCases by archive date (CST filename date):")
    archive_case_counts = Counter(
        archive_date
        for row in cases
        for archive_date in row["archive_dates_cst"].split(",")
    )
    for archive_date, count in sorted(archive_case_counts.items()):
        print(f"  {archive_date}: {count}")

    print("\nCases with annotated evidence by modality:")
    for modality in ("metric", "log", "trace"):
        count = sum(row[f"has_{modality}_evidence"] for row in cases)
        print(f"  {modality}: {count}/{len(cases)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dataset-root",
        type=Path,
        required=True,
        help="Path to the extracted AIOps2025 directory containing groundtruth.jsonl",
    )
    parser.add_argument(
        "--manifest-out",
        type=Path,
        default=Path("ml/outputs/aiops2025_case_manifest.csv"),
        help="CSV path for validated case metadata (default: ml/outputs/aiops2025_case_manifest.csv)",
    )
    args = parser.parse_args(argv)

    dataset_root = args.dataset_root.resolve()
    ground_truth_path = dataset_root / "groundtruth.jsonl"
    if not ground_truth_path.is_file():
        parser.error(f"Could not find {ground_truth_path}")

    try:
        cases = _load_ground_truth(ground_truth_path)
    except (OSError, ValueError) as exc:
        print(f"Metadata audit failed: {exc}", file=sys.stderr)
        return 2

    manifest_path = args.manifest_out.resolve()
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = list(cases[0].keys())
    with manifest_path.open("w", newline="", encoding="utf-8") as destination:
        writer = csv.DictWriter(destination, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(cases)

    _print_summary(cases, ground_truth_path)
    print(f"\nValidated case manifest: {manifest_path}")
    print("The manifest is metadata only; it is not a model feature file.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
