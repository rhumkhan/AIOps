import csv
import io
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from api.diagnosis import profile_for
from collector.registry import load_registry
from ml.evaluate_export_lab import CASES, CONTROL, summarize, validate
from ml.train_selective_diagnosis import COLUMNS, HEALTHY, SCHEMA, SUPPORTED, UNKNOWN
from scenarios import export_manifest
from scenarios.export_target import ExportWorkload


def test_export_registry_is_local_and_has_mapped_gauges():
    registry = load_registry(Path(__file__).parents[1]/"registry"/"export-lab.yaml")
    assert {r.base_url for r in registry} == {f"http://127.0.0.1:{p}" for p in ExportWorkload.ports}
    assert set(ExportWorkload.cases) == CASES
    for target in registry:
        mapping, timings = profile_for(target.name)
        assert len(mapping) == 8 and len(timings) == 2
    with pytest.raises(ValueError):
        ExportWorkload(9141, CONTROL)


@pytest.mark.parametrize("case,expected", [
    (CONTROL, 200), ("code error", 500), ("SQLite delay", 200), ("handler CPU work", 200),
    ("capacity rejection", 503), ("encoder lock wait", 200),
])
def test_csv_faults_are_reversible_and_counted(tmp_path, case, expected):
    target = ExportWorkload(9151, case)
    target.db = tmp_path / "index.db"
    db = sqlite3.connect(target.db)
    try:
        with db:
            db.execute("CREATE TABLE documents(title TEXT, metadata TEXT)")
            db.execute("INSERT INTO documents VALUES ('cloud, sample', '{}')")
    finally:
        db.close()
    target.active.set()
    target.requests = 4
    status, _ = target.handle_request()
    assert status == expected
    assert target.injections == int(case != CONTROL)
    metrics = dict(line.split() for line in target.render().decode().splitlines())
    assert int(metrics["handler_exceptions_total"]) == int(case == "code error")
    assert float(metrics["server_error_rate"]) == int(expected >= 500)
    if case in {"handler CPU work", "encoder lock wait", "SQLite delay"}:
        assert float(metrics["latency_seconds"]) >= .1
    target.active.clear()
    target.requests = 9
    status, content = target.handle_request()
    assert status == 200
    assert list(csv.reader(io.StringIO(content.decode())))[1] == ["cloud, sample", "2"]


def test_frozen_versions_reject_changes_and_overwrite(tmp_path, monkeypatch):
    monkeypatch.setattr(export_manifest, "ROOT", tmp_path)
    monkeypatch.setattr(export_manifest, "FILES", ("candidate",))
    (tmp_path/"ml"/"outputs").mkdir(parents=True)
    candidate = tmp_path/"candidate"
    candidate.write_text("first")
    run = str(uuid4())
    export_manifest.freeze(run)
    assert export_manifest.verify(run) == export_manifest.versions()
    candidate.write_text("changed")
    with pytest.raises(ValueError, match="differ"):
        export_manifest.verify(run)
    with pytest.raises(FileExistsError):
        export_manifest.freeze(run)


def test_never_score_training_or_partial_groups():
    start = datetime.now(timezone.utc)
    rows = [dict(run_id="test", fault_type=fault, service=f"export-lab-{i}", start_time=start,
                 end_time=start+timedelta(seconds=150)) for i, fault in enumerate(ExportWorkload.cases, 1)]
    model = SimpleNamespace(classes_=list(SUPPORTED | {HEALTHY, UNKNOWN}))
    bundle = dict(offline_only=True, schema=SCHEMA, columns=COLUMNS, model=model, runs=["train"])
    validate("test", rows, bundle)
    with pytest.raises(ValueError, match="six"):
        validate("test", rows[:-1], bundle)
    with pytest.raises(ValueError, match="excluding"):
        validate("test", rows, dict(bundle, runs=["test"]))


def test_missed_detection_is_not_a_withheld_cause():
    rows = [dict(truth=CONTROL, incident=None, alerts=[88]),
            dict(truth="code error", incident=None),
            dict(truth="capacity rejection", incident=77, rule=None, ml="code error",
                 expanded_rule=None, hybrid=None, resolved=True, ml_details=dict(outside_range=[]))]
    report = summarize(rows)
    assert report["missed"] == ["code error"]
    assert report["healthy_alerts"] == 1
    assert report["unfamiliar_in_range"] == ["capacity rejection"]
    assert report["methods_on_detected"]["ml"]["unsupported_issued"] == 1
    assert report["methods_on_detected"]["hybrid"]["withheld"] == 1
