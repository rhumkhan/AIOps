import hashlib
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from api import shadow
from api.main import app
from ml import train_selective_diagnosis as selective


class Cursor:
    def __init__(self, row):
        self.row = row

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def execute(self, sql, params=None):
        assert sql.lstrip().startswith(("SELECT", "SET LOCAL"))
        assert "fault_labels" not in sql

    def fetchone(self):
        return dict(self.row) if self.row else None


@pytest.fixture
def lab(monkeypatch):
    when = datetime.now(timezone.utc)
    row = dict(id=22, service_id=4, service="lab", source=shadow.SOURCE,
               detected_at=when, as_of=when + timedelta(minutes=5), evidence={})
    sessions = []
    connection = SimpleNamespace(set_session=lambda **opts: sessions.append(opts),
                                 cursor=lambda **kw: Cursor(row), close=lambda: None)
    monkeypatch.setenv("DATABASE_URL", "test")
    monkeypatch.delenv("AIOPS_HYBRID_SHADOW", raising=False)
    monkeypatch.setattr(shadow.psycopg2, "connect", lambda *a, **kw: connection)
    monkeypatch.setattr(shadow, "settings", lambda: (["lab"], "d"*64))
    mapping = {k: k for k in shadow.EXTENDED_METRICS}
    timings = {k: k for k in ("dependency_duration_seconds", "processing_duration_seconds")}
    monkeypatch.setattr(shadow.diagnosis, "diagnosis_config", lambda name: (mapping, timings, ()))
    evidence = dict(status="observed", metrics=timings,
                    operational_metrics=dict.fromkeys(shadow.SIGNALS, {}),
                    findings=[dict(operational_signals={"handler_exceptions_total": [1, 2]},
                                   impact_risk="Requests could fail.")])
    telemetry = dict(request_evidence=evidence, failed_scrapes=0)
    monkeypatch.setattr(shadow.diagnosis, "read_window", lambda *a, **kw: (telemetry, {}, []))
    monkeypatch.setattr(shadow.diagnosis, "rank", lambda summaries: {"status": "inconclusive"})
    monkeypatch.setattr(shadow, "MODEL", SimpleNamespace(stat=lambda: SimpleNamespace(st_mtime_ns=1)))
    monkeypatch.setattr(shadow, "load_bundle", lambda *a: {"schema": selective.SCHEMA})
    monkeypatch.setattr(selective, "extract", lambda cur, data: (None, None))
    monkeypatch.setattr(selective, "decide", lambda *a: dict(first="code error", cause="code error",
                                                            decision="code error", score=.8, outside_range=[]))
    with TestClient(app) as client:
        yield client, row, telemetry
    assert all(s == dict(readonly=True, isolation_level="REPEATABLE READ") for s in sessions)


URL = "/incidents/22/diagnosis"


def test_default_no_comparison_and_explicit_shadow(lab, monkeypatch):
    client, row, _ = lab
    seen = []
    monkeypatch.setattr(shadow, "log_comparison", seen.append)
    plain = client.get(URL).json()
    assert plain["incident"]["id"] == 22 and "shadow" not in plain and seen == []
    monkeypatch.setenv("AIOPS_HYBRID_SHADOW", "true")
    assert client.get(URL).json() == plain and seen == [22]
    report = client.get(URL+"/shadow").json()
    assert report["mode"] == "shadow" and report["affects_incident"] is False
    assert report["reason"] == "agreement"
    assert report["comparison"]["hybrid"] == "handler_exceptions_total"
    assert seen == [22]  # Preview does not schedule another comparison.
    row.clear()
    assert client.get(URL+"/shadow").status_code == 404
    assert client.get("/incidents/0/diagnosis/shadow").status_code == 422


def test_unregistered_source_and_incomplete_windows_do_not_load_model(lab, monkeypatch):
    client, row, telemetry = lab
    monkeypatch.setattr(shadow, "load_bundle", lambda *a: pytest.fail("unexpected model access"))
    row["source"] = "threshold_availability"
    assert client.get(URL+"/shadow").json()["status"] == "not_enabled"
    row.update(source=shadow.SOURCE, service="unregistered")
    assert client.get(URL+"/shadow").json()["status"] == "not_enabled"
    row.update(service="lab", as_of=row["detected_at"])
    assert client.get(URL+"/shadow").json()["status"] == "collecting"
    row["as_of"] += timedelta(minutes=5)
    telemetry["failed_scrapes"] = 1
    assert client.get(URL+"/shadow").json()["status"] == "insufficient_evidence"
    telemetry["failed_scrapes"] = 0
    del telemetry["request_evidence"]["operational_metrics"]["handler_cpu_seconds"]
    assert client.get(URL+"/shadow").json()["status"] == "insufficient_evidence"


def test_optional_failure_isolated_from_original_response(lab, monkeypatch, caplog):
    client, _, _ = lab
    plain = client.get(URL).json()
    monkeypatch.setenv("AIOPS_HYBRID_SHADOW", "true")

    def unavailable(*args):
        raise FileNotFoundError("private model path")

    monkeypatch.setattr(shadow, "load_bundle", unavailable)
    assert client.get(URL+"/shadow").json()["status"] == "model_unavailable"
    monkeypatch.setattr(shadow, "shadow", unavailable)
    with caplog.at_level(logging.WARNING):
        assert client.get(URL).json() == plain
    assert "private model path" not in caplog.text


def test_shadow_abstains_on_unclean_reference(lab, monkeypatch):
    client, _, _ = lab

    def invalid(*args):
        raise ValueError("reset")

    monkeypatch.setattr(selective, "extract", invalid)
    report = client.get(URL+"/shadow").json()
    assert report["status"] == "insufficient_evidence"
    assert "probable_root_cause" not in report


def test_raw_ranking_never_overrides_service_exclusions(lab, monkeypatch):
    client, _, _ = lab
    mapping, timings, _ = shadow.diagnosis.diagnosis_config("lab")
    monkeypatch.setattr(shadow.diagnosis, "diagnosis_config", lambda name: (mapping, timings, ("code error",)))
    report = client.get(URL+"/shadow").json()
    assert report["comparison"]["ml"] is None
    assert report["model_status"] == "excluded"
    assert report["reason"] == "rule_only"


def test_logging_omits_raw_findings_and_service_details(monkeypatch):
    messages = []
    monkeypatch.setattr(shadow, "shadow", lambda n: dict(incident_id=n, status="suggestion",
                        service="private", evidence=[{"body": "sensitive"}]))
    monkeypatch.setattr(shadow.logger, "info", lambda msg, payload: messages.append(payload))
    shadow.log_comparison(22)
    assert len(messages) == 1 and "suggestion" in messages[0]
    assert "private" not in messages[0] and "sensitive" not in messages[0]


def test_model_integrity_checked_before_load(tmp_path, monkeypatch):
    import joblib

    path = tmp_path / "shadow.joblib"
    path.write_bytes(b"unexpected")
    monkeypatch.setattr(shadow, "MODEL", path)
    monkeypatch.setattr(joblib, "load", lambda f: pytest.fail("unverified artifact"))
    with pytest.raises(ValueError, match="digest mismatch"):
        shadow.load_bundle(hashlib.sha256(b"expected").hexdigest(), path.stat().st_mtime_ns)
