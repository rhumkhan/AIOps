import csv
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient

from api import advisory, main, shadow
from ml import reproduce_selective as build
from ml.train_selective_diagnosis import COLUMNS, HEALTHY, UNKNOWN, UNSUPPORTED


def test_csv_separates_targets_and_keeps_control_pairs(tmp_path):
    labels = [dict(label=label, split_group_id="group1", service="example", incident_id=i)
              for i, label in enumerate(("code error", UNSUPPORTED))]
    pairs = np.arange(4 * len(COLUMNS), dtype=float).reshape(2, 2, -1)
    stats = build.save_matrix(tmp_path, pairs, labels)
    assert stats["rows"] == 4 and stats["columns"] == 11
    assert stats["targets"] == {HEALTHY: 2, "code error": 1, UNKNOWN: 1}
    with (tmp_path / "features.csv").open(newline="") as f:
        reader = csv.reader(f)
        assert tuple(next(reader)) == COLUMNS
        np.testing.assert_array_equal(np.array(list(reader), dtype=float), pairs.reshape(4, -1))
    with (tmp_path / "targets.csv").open(newline="") as f:
        rows = list(csv.DictReader(f))
    assert [r["target"] for r in rows] == [HEALTHY, "code error", HEALTHY, UNKNOWN]
    assert [r["paired_incident_id"] for r in rows] == ["0", "0", "1", "1"]


def test_extract_uses_detection_time(monkeypatch):
    monkeypatch.setattr(build, "extract", lambda cur, row: (row["start_time"], row["detected_at"]))
    rows = [dict(start_time=1, detected_at=4)]
    assert build.paired_inputs(None, rows).tolist() == [[4, 4]]
    assert rows[0]["start_time"] == 1


def test_each_pair_needs_one_held_out_prediction(monkeypatch):
    monkeypatch.setattr(build, "splits", lambda *a, **kw: [])
    with pytest.raises(ValueError, match="Missing validation"):
        build.cross_validate([], [dict(label="code error")])


def test_diagnosis_exposes_advisory_only_when_requested(monkeypatch):
    incident = dict(id=12, probable_root_cause="original")
    monkeypatch.delenv("AIOPS_HYBRID_SHADOW", raising=False)
    monkeypatch.setattr(main.diagnosis, "diagnosis", lambda n: {"incident": dict(incident)})
    monkeypatch.setattr(advisory, "lookup", lambda r: dict(status="pending"))
    with TestClient(main.app) as client:
        url = "/incidents/12/diagnosis"
        assert client.get(url).json() == {"incident": incident}
        assert client.get(url+"?include_advisory=true").json() == {
            "incident": incident, "advisory": {"status": "pending"}}


def test_policy_changes_when_exclusions_change(tmp_path, monkeypatch):
    monkeypatch.setattr(shadow, "CONFIG", tmp_path / "shadow.yaml")
    monkeypatch.setattr(shadow.diagnosis, "CONFIG", tmp_path / "diagnosis.yaml")
    shadow.CONFIG.write_text("services: [example]\nmodel_sha256: " + "a"*64 +
                             "\nadvisory_sha256: " + "b"*64)
    shadow.diagnosis.CONFIG.write_text("services: {}")
    services, digest, version = advisory.configuration()
    assert digest == "b"*64
    shadow.diagnosis.CONFIG.write_text("services: {}\nunsupported_fault_types: {example: [code error]}")
    assert advisory.configuration()[2] != version
    assert not advisory.eligible("example", shadow.SOURCE, services)
    assert not advisory.eligible("unregistered", shadow.SOURCE, services)
    assert not advisory.eligible("example", "threshold_availability", services)


@pytest.mark.parametrize("status", ["collecting", "not_enabled", "model_unavailable"])
def test_transient_status_never_saved(monkeypatch, status):
    monkeypatch.setattr(shadow, "evaluate", lambda *a, **kw: dict(status=status))
    with pytest.raises(ValueError, match="deferred"):
        advisory.record(None, {}, "a"*64, "b"*64, {})


@pytest.mark.parametrize("status", ["suggestion", "insufficient_evidence"])
def test_save_once_without_incident_or_label_updates(monkeypatch, status):
    def execute(sql, args):
        assert "INSERT INTO ml_predictions" in sql and "ON CONFLICT DO NOTHING" in sql
        assert "fault_labels" not in sql and "UPDATE" not in sql
        assert args[:3] == (123, "a"*64, "b"*64)
        assert args[3].adapted["status"] == status
    cur = SimpleNamespace(execute=execute, rowcount=1)
    monkeypatch.setattr(shadow, "evaluate", lambda *a, **kw: dict(status=status))
    assert advisory.record(cur, {"id": 123}, "a"*64, "b"*64, {"schema": "test"}) == 1


def test_bad_config_does_not_override_incident(monkeypatch):
    def missing():
        raise FileNotFoundError("secret")
    monkeypatch.setattr(advisory, "configuration", missing)
    assert advisory.lookup({}) == {"mode": "advisory", "affects_incident": False, "status": "unavailable"}
