"""Verify, extract, and combine all labeled AIOps2025 archive dates."""

from __future__ import annotations

import argparse
import csv
import hashlib
import subprocess
import sys
import tarfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from inspect_aiops2025 import _load_ground_truth, _sha256
from extract_aiops2025_features import FEATURE_SCHEMA_VERSION


def _read_checksums(path: Path) -> dict[str, str]:
    checksums: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        parts = line.strip().split()
        if len(parts) == 2 and parts[1].endswith(".tar.gz"):
            checksums[parts[1]] = parts[0].lower()
    return checksums


def _md5(path: Path) -> str:
    digest = hashlib.md5()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _safe_extract(archive: Path, destination: Path, expected_root: str) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, "r|gz", bufsize=1024 * 1024) as source:
        for member in source:
            name = PurePosixPath(member.name)
            if name.is_absolute() or ".." in name.parts:
                raise ValueError(f"Unsafe archive path in {archive.name}: {member.name}")
            if any(part.startswith("._") for part in name.parts):
                continue
            if not name.parts or name.parts[0] != expected_root:
                raise ValueError(f"Unexpected top-level path in {archive.name}: {member.name}")
            if member.issym() or member.islnk() or member.isdev():
                raise ValueError(f"Unsupported link/device entry in {archive.name}: {member.name}")
            source.extract(member, destination, filter="data")


def _reusable(features, metadata, ids, archive_md5, truth_sha):
    if not features.exists() or not metadata.exists():
        return False
    with features.open(newline="", encoding="utf-8") as f, metadata.open(newline="", encoding="utf-8") as m:
        rows = list(csv.DictReader(m))
        feature_rows = list(csv.DictReader(f))
    return (
        len(rows) == len(ids)
        and {row["case_id"] for row in rows} == ids
        and [row["case_id"] for row in rows] == [row["case_id"] for row in feature_rows]
        and all(None not in row.values() for row in feature_rows)
        and all(row.get("feature_schema_version") == FEATURE_SCHEMA_VERSION
                and row.get("groundtruth_sha256") == truth_sha
                and row.get("archive_md5") == archive_md5 for row in rows)
    )


def _combine_csv(paths: list[Path], output: Path, expected_ids: list[str]) -> None:
    rows = {}
    all_fields = set()
    for path in paths:
        with path.open(newline="", encoding="utf-8") as source:
            reader = csv.DictReader(source)
            all_fields.update(reader.fieldnames or [])
            for row in reader:
                case_id = row.get("case_id", "")
                if not case_id or case_id in rows:
                    raise ValueError(f"Missing or duplicate case_id in {path}: {case_id!r}")
                rows[case_id] = row
    if set(rows) != set(expected_ids):
        raise ValueError(f"Case IDs differ from ground truth for {output.name}")
    fields = ["case_id", *sorted(all_fields - {"case_id"})]
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", newline="", encoding="utf-8") as destination:
        writer = csv.DictWriter(destination, fieldnames=fields, extrasaction="raise")
        writer.writeheader()
        writer.writerows(rows[key] for key in expected_ids)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset-root", type=Path, default=Path("ml/data/aiops2025"))
    parser.add_argument("--output-dir", type=Path, default=Path("ml/outputs"))
    parser.add_argument("--workers", type=int, choices=(1, 2, 3), default=1)
    parser.add_argument("--resume", action="store_true", help="Reuse completed daily outputs with matching inputs and schema")
    args = parser.parse_args(argv)
    repo_root = Path(__file__).resolve().parents[1]
    dataset_root = args.dataset_root.resolve()
    output_dir = args.output_dir.resolve()

    checksum_file = dataset_root / "checksums.md5"
    groundtruth_path = dataset_root / "groundtruth.jsonl"
    try:
        checksums = _read_checksums(checksum_file)
        cases = _load_ground_truth(groundtruth_path)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    labeled_dates = sorted({
        date for row in cases
        for date in row["archive_dates_cst"].split(",")
    })
    feature_files: list[Path] = []
    metadata_files: list[Path] = []
    extractor = repo_root / "ml" / "extract_aiops2025_features.py"

    truth_sha = _sha256(groundtruth_path)

    def prepare_day(date):
        archive_name = f"{date}.tar.gz"
        archive = dataset_root / archive_name
        expected = checksums.get(archive_name)
        if not expected or not archive.is_file():
            raise ValueError(f"Missing archive or published checksum for {archive_name}")
        actual = _md5(archive)
        if actual != expected:
            raise ValueError(f"MD5 mismatch for {archive_name}: expected {expected}, got {actual}")

        features = output_dir / f"aiops2025_features_{date}.csv"
        metadata = output_dir / f"aiops2025_metadata_{date}.csv"
        ids = {case["case_id"] for case in cases if case["archive_dates_cst"] == date}
        if args.resume and _reusable(features, metadata, ids, actual, truth_sha):
            print(f"Reusing {date}", flush=True)
            return features, metadata
        print(f"Preparing {date}", flush=True)
        with TemporaryDirectory(dir=dataset_root) as temp:
            _safe_extract(archive, Path(temp), date)
            subprocess.run([
                sys.executable, str(extractor),
                "--dataset-root", str(dataset_root),
                "--archive-dir", str(Path(temp) / date),
                "--archive-date", date,
                "--output-dir", str(output_dir),
            ], cwd=repo_root, check=True)
        return features, metadata

    try:
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            for features, metadata in pool.map(prepare_day, labeled_dates):
                feature_files.append(features)
                metadata_files.append(metadata)
    except (OSError, ValueError, tarfile.TarError, subprocess.CalledProcessError) as exc:
        parser.error(str(exc))

    expected_ids = [row["case_id"] for row in cases]
    with TemporaryDirectory(dir=output_dir) as staging:
        features = Path(staging) / "aiops2025_features.csv"
        metadata = Path(staging) / "aiops2025_metadata.csv"
        _combine_csv(feature_files, features, expected_ids)
        _combine_csv(metadata_files, metadata, expected_ids)
        features.replace(output_dir / features.name)
        metadata.replace(output_dir / metadata.name)

    print(f"Combined cases: {len(expected_ids)}")
    print(f"Combined feature file: {output_dir / 'aiops2025_features.csv'}")
    print(f"Combined metadata file: {output_dir / 'aiops2025_metadata.csv'}")
    print("case_id is a join key only; exclude it and the metadata file from model inputs.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
