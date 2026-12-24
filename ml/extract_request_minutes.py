"""Cache the namespace request time series from verified AIOps2025 archives."""

import io
import json
import tarfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath

import pyarrow.parquet as pq

from .extract_aiops2025_features import _digest, _expected_archive_md5
from .inspect_aiops2025 import _load_ground_truth


ROOT = Path("ml/data/aiops2025")
CACHE = Path("ml/outputs/request_minutes")
FIELDS = ("request", "response", "rrt", "rrt_max", "error_ratio", "server_error_ratio",
          "client_error_ratio", "timeout")


def checksum(day):
    expected = _expected_archive_md5(ROOT / "checksums.md5", f"{day}.tar.gz")
    if not expected:
        raise ValueError(f"Missing archive checksum for {day}")
    return expected


def extract(day):
    archive = ROOT / f"{day}.tar.gz"
    destination = CACHE / f"{day}.json"
    expected = checksum(day)
    if destination.exists() and json.loads(destination.read_text())["archive_md5"] == expected:
        return
    if _digest(archive, "md5") != expected:
        raise ValueError(f"Archive checksum mismatch for {day}")
    target = PurePosixPath(day, "metric-parquet", "apm", f"pod_ns_hipstershop_{day}.parquet")
    with tarfile.open(archive, "r|gz", bufsize=1024*1024) as stream:
        for member in stream:
            if member.isfile() and PurePosixPath(member.name) == target:
                if member.size > 16*1024*1024:
                    raise ValueError(f"Unexpected APM file size in {archive}")
                with stream.extractfile(member) as source:
                    rows = pq.read_table(io.BytesIO(source.read()), columns=["time", *FIELDS]).to_pylist()
                break
        else:
            raise ValueError(f"Missing {target}")
    tmp = destination.with_suffix(".tmp")
    tmp.write_text(json.dumps({"archive_md5": expected, "rows": rows}, allow_nan=False))
    tmp.replace(destination)
    print(day, len(rows), "minute samples", flush=True)


if __name__ == "__main__":
    CACHE.mkdir(parents=True, exist_ok=True)
    dates = sorted({r["archive_dates_cst"] for r in _load_ground_truth(ROOT / "groundtruth.jsonl")})
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(extract, dates))
