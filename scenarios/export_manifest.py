"""Record the local candidate and rule files before running the export experiment."""

import hashlib
import json
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = "ml/outputs/selective_request_v1_offline.joblib"
FILES = (BUNDLE, "ml/hybrid_diagnosis.py", "api/operational_evidence.py", "api/request_evidence.py",
         "ml/train_selective_diagnosis.py", "ml/evaluate_diversity_lab.py", "api/request_features.py",
         "api/diagnosis.py", "registry/diagnosis.yaml", "registry/export-lab.yaml", "scenarios/export_target.py")


def versions():
    return {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest().upper() for name in FILES}


def manifest_path(run):
    return ROOT / "ml" / "outputs" / f"export_lab_{UUID(run)}_versions.json"


def freeze(run):
    hashes = versions()
    with manifest_path(run).open("x", encoding="utf8") as f:
        json.dump(hashes, f, indent=2)


def verify(run):
    recorded = json.loads(manifest_path(run).read_text(encoding="utf8"))
    if recorded != versions():
        raise ValueError("Export experiment files differ from the pre-run versions")
    return recorded
