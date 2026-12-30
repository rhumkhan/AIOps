import pytest
import yaml
from fastapi.testclient import TestClient

from api import advisory, main, pipeline, pipeline_model as model
from ml.validate_pipeline import ROOT, counts, metrics


@pytest.fixture
def cfg():
    return yaml.safe_load((ROOT/"registry"/"pipeline-lab.yaml").read_text())


def poll(cfg, instance="job", seconds=3, rows=10):
    return [("up", 1, {})] + metrics(cfg, instance, seconds, rows)[1:]


def change(samples, name, value):
    return [(key, value if name == key else original, tags) for key, original, tags in samples]


def test_repeated_polls_and_restarts(cfg):
    state = {}
    sample = poll(cfg)
    first, = model.observations(sample, cfg, state)
    assert first["duration_seconds"] == 3 and first["records"] == 10
    assert model.observations(sample, cfg, state) == []
    for name in ("count", "outcomes", "fetches"):
        sample = change(sample, cfg[name], 2)
    second, = model.observations(change(sample, cfg["sum"], 8), cfg, state)
    assert second["duration_seconds"] == 5 and second["ordinal"] == 2
    assert model.observations(poll(cfg), cfg, state) == []
    restarted, = model.observations(poll(cfg, "other"), cfg, state)
    assert restarted["ordinal"] == 1


def test_counter_gap_does_not_create_fake_durations(cfg):
    state = {}
    samples = poll(cfg)
    for name in ("count", "outcomes"):
        samples = change(samples, cfg[name], 3)
    assert model.observations(samples, cfg, state) == []
    for name in ("count", "outcomes"):
        samples = change(samples, cfg[name], 4)
    row, = model.observations(change(samples, cfg["sum"], 10), cfg, state)
    assert row["ordinal"] == 4 and row["duration_seconds"] == 7


def test_incomplete_or_duplicate_signals_are_never_imputed(cfg):
    raw = poll(cfg)
    for invalid in (raw + [raw[2]], change(raw, "up", 0), change(raw, cfg["sum"], float("nan")),
                    change(raw, cfg["count"], 1.5), change(raw, cfg["outcomes"], 0)):
        assert not model.observations(invalid, cfg, {})
    sparse, = model.observations([x for x in raw if x[0] != cfg["records"]], cfg, {})
    assert sparse["records"] is None


def test_failure_evidence_is_separate_from_ml(cfg):
    raw = poll(cfg)
    for name, _, labels in raw:
        if name in (cfg["outcomes"], cfg["fetches"]):
            labels[cfg["outcome_label"]] = cfg["failure"]
    row, = model.observations(raw, cfg, {})
    report = model.assess(row, [])
    assert report["model"]["status"] == "insufficient_history"
    assert report["model"]["score"] is None
    assert report["rule_signals"] == ["stage_failed", "fetch_error"]
    assert report["probable_root_cause"] and report["affects_incident"] is False


def test_chronological_fit_drops_failed_rows_and_absent_fields(monkeypatch):
    seen = []
    def score(train, example):
        seen.append((train, example))
        return .8
    monkeypatch.setattr(model, "anomaly_score", score)
    history = [dict(failed=False, duration_seconds=i+1, records=i) for i in range(16)]
    sample = dict(failed=False, duration_seconds=100)
    preview = model.assess(sample, history[:4])
    assert preview["model"]["preview_only"] and preview["model"]["status"] == "insufficient_history"
    full = model.assess(sample, history + [dict(failed=True, duration_seconds=400)])
    assert seen[-1] == ([[i+1] for i in range(16)], [100])
    assert full["model"]["status"] == "unusual"
    assert full["probable_root_cause"] is None
    assert full["rule_signals"] == ["slow_stage"]
    assert model.assess(sample, [history[0]]*16)["model"]["status"] == "no_variation"


def test_isolation_forest_is_reproducible():
    x = [[i, i+1] for i in range(32)]
    assert model.anomaly_score(x, [50, 70]) == model.anomaly_score(x, [50, 70])


def test_assessment_at_detection_excludes_future_stages(monkeypatch):
    monkeypatch.setattr(pipeline, "profiles", lambda: {"batch": {}})
    monkeypatch.setattr(pipeline, "lookup", lambda service, limit, anchor:
                        dict(service=service, anchor=anchor, affects_incident=False))
    report = advisory.lookup(dict(service="batch", detected_at=10, source="threshold_metric"))
    assert report == dict(service="batch", anchor=10, affects_incident=False)


def test_pipeline_route_and_limit(monkeypatch):
    monkeypatch.setattr(pipeline, "lookup", lambda s, n: {"stages": [], "limit": n} if s == "test" else None)
    with TestClient(main.app) as client:
        assert client.get("/services/test/pipeline-anomalies?limit=4").json()["limit"] == 4
        assert client.get("/services/test/pipeline-anomalies?limit=500").status_code == 422
        assert client.get("/services/unregistered/pipeline-anomalies").status_code == 404


def test_validation_counts_withheld_separately():
    cases = [dict(fault="control", ml=True), dict(fault="delay", ml=False),
             dict(fault="partial_output", ml=None)]
    assert counts(cases, "ml") == dict(tp=0, tn=0, fp=1, fn=1, withheld=1)
