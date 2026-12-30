from copy import deepcopy

import pytest

from api import pipeline_robust as robust
from ml.compare_pipeline import evaluate, summary


def series(n):
    return [dict(duration_seconds=10+i%5, records=90+i%9) for i in range(n)]


def test_relative_deviations_and_one_sided_signals():
    baseline = robust.reference(series(32))
    assert baseline["duration_seconds"]["median"] == 12
    assert baseline["duration_seconds"]["mad"] == 1
    assert robust.deviations({"duration_seconds": 10, "records": 120}, baseline) == {
        "duration_seconds": 0, "records": 0}
    scores = robust.deviations(dict(duration_seconds=20, records=25), baseline)
    assert min(scores.values()) > robust.MAD_LIMIT
    multiplied = [{k: v*100 for k, v in row.items()} for row in series(32)]
    assert robust.deviations(dict(duration_seconds=2000, records=2500),
                             robust.reference(multiplied)) == pytest.approx(scores)


def test_constant_series_uses_relative_floor_without_dividing_by_zero():
    history = [dict(duration_seconds=10, records=0)]*64
    result = robust.compare(dict(duration_seconds=12, records=0), history, 16, .6, experiment=True)
    assert result["mad"]["score"] == 4 and result["mad"]["status"] == "unusual"
    assert "records" not in result["mad"]["deviations"]
    assert result["directional_forest"]["status"] == result["combined"] == "no_variation"


def test_two_history_requirements_and_missing_measurements():
    row = dict(duration_seconds=11, records=None)
    assert robust.compare(row, series(15), 16, .6)["mad"]["status"] == "insufficient_history"
    result = robust.compare(row, series(63), 16, .6)
    assert result["mad"]["status"] == "within_baseline"
    assert result["calibrated_mad"]["status"] == "insufficient_history"
    assert "directional_forest" not in result and "combined" not in result
    assert "records" not in result["mad"]["deviations"]
    history = series(64)
    history[2]["records"] = None
    result = robust.compare(dict(duration_seconds=11, records=90), history, 16, .6, experiment=True)
    assert result["directional_forest"]["features"] == ["duration_seconds"]


def test_calibration_and_query_never_change_fit(monkeypatch):
    snapshots = []
    def fake(fit, calib, sample, floor):
        snapshots.append((fit, calib, sample))
        return {"status": "unusual", "score": .7}
    monkeypatch.setattr(robust, "calibrated_forest", fake)
    history = series(64)
    normal = robust.compare(dict(duration_seconds=12, records=94), history, 16, .6, experiment=True)
    altered = deepcopy(history)
    altered[32]["duration_seconds"] = 200
    drop = robust.compare(dict(duration_seconds=10, records=30), altered, 16, .6, experiment=True)
    assert snapshots[0][0] == snapshots[1][0]
    assert snapshots[0][1] != snapshots[1][1] and snapshots[0][2] != snapshots[1][2]
    assert normal["combined"] == "within_baseline"
    assert drop["combined"] == "unusual"


def test_calibration_floor_and_reproducibility():
    data = [[float(i)] for i in range(32)]
    first = robust.calibrated_forest(data, data, [100], .6)
    second = robust.calibrated_forest(data, data, [0], .6)
    assert first["threshold"] == second["threshold"] >= .6
    with pytest.raises(ValueError):
        robust.calibrated_forest(data, data[:-1], [100], .6)


def test_thresholds_are_fixed_before_test_and_only_flag_adverse_changes():
    normal = dict(duration_seconds=10., records=100)
    history = [normal]*64
    def result(seconds, records):
        row = dict(duration_seconds=seconds, records=records)
        return robust.compare(row, history, 16, .6)["calibrated_mad"]
    first = result(10., 100)
    assert first["thresholds"] == {"duration_seconds": 10., "records": 5.}
    assert not result(15., 75)["signals"]
    assert not result(1., 200)["signals"]
    assert result(16., 74)["signals"] == ["duration_seconds", "records"]
    assert result(100., 1)["thresholds"] == first["thresholds"]


def test_calibration_tail_and_incomplete_fields():
    rows = [dict(duration_seconds=10., records=100)]*32
    calibration = rows[:30]+[dict(duration_seconds=20.), dict(duration_seconds=30.)]
    stats = robust.reference(rows)
    result = robust.calibrated_mad(stats, calibration, dict(duration_seconds=18., records=10))
    assert result["thresholds"] == {"duration_seconds": 20.}
    assert result["status"] == "within_baseline"
    with pytest.raises(ValueError):
        robust.calibrated_mad(stats, calibration[:-1], rows[0])


def test_held_out_evaluation_rejects_run_leakage_and_bad_chronology():
    faults = (["reference"]*32 + ["calibration"]*32 + ["control"]*32
              + ["delay"]*16 + ["partial_output"]*16)
    rows = [dict(when=i, run=i, fault=f, measurements={"failed": False}) for i, f in enumerate(faults)]
    for problem in (dict(run=0), dict(when=0), dict(fault="reference")):
        with pytest.raises(ValueError, match="overlapping"):
            evaluate(rows[:-1] + [dict(rows[-1], **problem)])


def test_summary_separates_coverage_from_correctness():
    rows = [dict(fault="control", ml=None), dict(fault="control", ml=True),
            dict(fault="delay", ml=False), dict(fault="partial_output", ml=True)]
    result = summary(rows, "ml")
    assert result["coverage"] == .75 and result["withheld"] == 1
    assert result["precision"] == result["recall"] == result["f1"] == .5
    assert result["partial_hits"] == 1 and result["delay_hits"] == 0
