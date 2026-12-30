import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest

from api.diagnosis import profile_for
from api.request_features import EXTENDED_METRICS
from collector.registry import load_registry
from ml.evaluate_search_lab import CASES, rank, score, summarize, validate
from scenarios.search_target import CASES as SCENARIOS, PORTS, SearchWorkload


class Estimator:
    classes_ = np.array(["simulated delivery delay", "code error", "SQLite delay"])

    def predict_proba(self, x):
        return np.array([[.91, .06, .03]])


def bundle():
    return dict(columns=("a",), lower=[0], upper=[1], model=Estimator())


def test_ranking_withholds_missing_and_out_of_range():
    assert rank(bundle(), None)["issued"] is None
    rejected = rank(bundle(), {"a": 4})
    assert rejected["outside_range"] == ["a"] and rejected["issued"] is None
    with pytest.raises(ValueError, match="Non-finite"):
        rank(bundle(), {"a": float("nan")})


def test_unknown_latency_requires_direct_evidence(monkeypatch):
    monkeypatch.setattr("ml.evaluate_search_lab.features", lambda telemetry: {"a": .5})
    for signal in (None, "database_duration_seconds"):
        finding = {"operational_signals": {signal: [1, 2]} if signal else {}}
        row = score({"request_evidence": {"findings": [finding]}}, {"candidate": bundle()})
        assert row["models"]["candidate"]["issued"] == "simulated delivery delay"
        assert row["models"]["candidate"]["corroborated"] is None


def test_only_an_unambiguous_signal_supports_the_first_choice(monkeypatch):
    monkeypatch.setattr("ml.evaluate_search_lab.features", lambda telemetry: {"a": .5})
    model = bundle()
    model["model"].classes_ = np.array(["code error", "simulated delivery delay", "SQLite delay"])
    signals = {"handler_exceptions_total": [2, 3]}
    evidence = {"request_evidence": {"findings": [{"operational_signals": signals}]}}
    assert score(evidence, {"model": model})["models"]["model"]["corroborated"] == "code error"
    signals["storage_write_failures_total"] = [2, 3]
    assert score(evidence, {"model": model})["models"]["model"]["corroborated"] is None


def test_missed_or_healthy_cases_do_not_contribute_to_diagnosis_accuracy():
    results = [
        dict(incident=None, truth="healthy control", predicted="code error"),
        dict(incident=None, truth="code error", predicted="code error"),
        dict(incident=1, truth="SQLite delay", predicted="SQLite delay"),
        dict(incident=2, truth="rate limiting", predicted=None),
        dict(incident=3, truth="admission delay", predicted="simulated delivery delay"),
    ]
    counts = summarize(results, lambda r: r["predicted"])
    assert counts == dict(known_correct=1, known_missed=1, known_wrong=0, known_withheld=0,
                          unknown_withheld=1, unknown_false_attributions=1, unknown_missed=0)


def test_search_evaluator_requires_complete_synchronized_run():
    start = datetime.now(timezone.utc)
    rows = [dict(start_time=start, end_time=start+timedelta(seconds=150), run_id="group",
                 service_id=i, fault_type=case) for i, case in enumerate(SCENARIOS)]
    validate(rows)
    with pytest.raises(ValueError):
        validate(rows[1:])
    rows[0]["run_id"] = "other"
    with pytest.raises(ValueError):
        validate(rows)


def test_only_reviewed_loopback_targets_are_used():
    assert set(SCENARIOS) == CASES
    services = load_registry(Path(__file__).parents[1]/"registry"/"search-lab.yaml")
    assert {s.base_url for s in services} == {f"http://127.0.0.1:{p}" for p in PORTS}
    for s in services:
        mapping, timings = profile_for(s.name)
        assert set(mapping) == set(EXTENDED_METRICS)
        assert set(timings) == {"dependency_duration_seconds", "processing_duration_seconds"}
    with pytest.raises(ValueError):
        SearchWorkload(8000, "code error")


@pytest.mark.parametrize("case,expected", [
    ("healthy control", 200), ("code error", 500), ("rate limiting", 429),
    ("admission delay", 200), ("SQLite delay", 200),
])
def test_search_fault_is_local_and_reversible(tmp_path, case, expected):
    fixture = SearchWorkload(9141, case)
    fixture.db = tmp_path / "index.db"
    db = sqlite3.connect(fixture.db)
    try:
        with db:
            db.execute("CREATE TABLE documents(title TEXT, metadata TEXT)")
            db.execute("INSERT INTO documents VALUES ('cloud guide', '{}')")
    finally:
        db.close()
    fixture.active.set()
    fixture.requests = 4
    assert fixture.search()[0] == expected
    metrics = dict(line.split() for line in fixture.render().decode().splitlines())
    assert int(metrics["request_violations_total"]) == int(case != "healthy control")
    assert int(metrics["handler_exceptions_total"]) == int(case == "code error")
    if case == "SQLite delay":
        assert float(metrics["database_duration_seconds"]) >= .1
    if case == "admission delay":
        assert float(metrics["latency_seconds"]) - float(metrics["processing_duration_seconds"]) >= .1
    fixture.active.clear()
    fixture.requests = 9
    status, body = fixture.search()
    assert status == 200 and json.loads(body) == [["cloud guide", {}]]
    assert fixture.injections == int(case != "healthy control")
