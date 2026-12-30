import json
from itertools import product

import pytest

from ml.evaluate_request_lab import diagnose
from scenarios import run_diversity_batch as batch


def test_complete_schedule_covers_every_assignment_at_both_loads():
    jobs = batch.plan(16, 821)
    assert {(j["rotation"], j["variable"]) for j in jobs} == set(product(range(8), [True, False]))
    assert len({j["seed"] + port for j in jobs for port in range(9131, 9139)}) == 128
    for first, second in zip(jobs[::2], jobs[1::2]):
        assert first["rotation"] + 4 == second["rotation"]
        assert first["variable"] == second["variable"]


def test_resume_retries_incomplete_and_skips_completed(tmp_path, monkeypatch):
    config = dict(include=["existing"], jobs=batch.plan(2, 821))
    path = tmp_path / "state.json"
    done = {"existing"}
    calls = []
    monkeypatch.setattr(batch, "complete", lambda cur, run: run in done)

    def run_lab(args, on_start):
        run = f"run-{len(calls)}"
        calls.append(args)
        on_start(run)
        assert run in path.read_text()
        if run == "run-0":
            raise KeyboardInterrupt()
        done.add(run)
        return run

    monkeypatch.setattr(batch, "run_lab", run_lab)

    def resume(limit):
        return batch.collect(batch.load_state(path, config), path, None, limit)

    with pytest.raises(KeyboardInterrupt):
        resume(2)
    assert resume(0) == ["existing"]
    assert resume(1) == ["existing", "run-1"]
    assert resume(1) == resume(2) == ["existing", "run-1", "run-2"]
    assert len(calls) == 3
    assert calls[0] == calls[1] == ["--diversity", "--traffic-seed", "821", "--rotate", "1", "--variable-load"]
    assert calls[2] == ["--diversity", "--traffic-seed", "829", "--rotate", "5", "--variable-load"]
    assert json.loads(path.read_text())["attempts"] == [["run-0", "run-1"], ["run-2"]]
    with pytest.raises(ValueError, match="original batch"):
        batch.load_state(path, dict(config, jobs=batch.plan(2, 822)))
    done.remove("run-1")
    with pytest.raises(ValueError, match="Previously completed"):
        resume(1)


def test_resume_after_database_commit_before_checkpoint(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    config = dict(include=[], jobs=batch.plan(1, 821))
    state = batch.load_state(path, config)
    state["attempts"][0].append("committed")
    monkeypatch.setattr(batch, "complete", lambda cur, run: run == "committed")
    assert batch.collect(state, path, None, 0) == ["committed"]
    assert batch.load_state(path, config)["completed"] == ["committed"]


def test_plan_does_not_connect_and_rejects_invalid_names(monkeypatch, capsys):
    monkeypatch.setattr(batch, "local_database_url", lambda: pytest.fail("unexpected connection"))
    batch.main(["--batch", "trial", "--runs", "16", "--plan"])
    assert "128 new examples" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        batch.main(["--batch", "../escape", "--runs", "1"])
    with pytest.raises(ValueError, match="Repeated"):
        batch.combine(["x", "x"], "trial")


def test_fetch_receives_only_incident_id_and_rejects_mismatched_service():
    ids = []

    def fetch(incident_id):
        ids.append(incident_id)
        return dict(incident=dict(id=incident_id, service="different"), ml={})

    row = dict(incident_id=12, service="original", fault_type="hidden")
    with pytest.raises(RuntimeError, match="matching local incident"):
        diagnose(row, fetch=fetch)
    assert ids == [12]
    row["incident_id"] = None
    assert diagnose(row, fetch=fetch)[0]["status"] == "not_detected"
    assert ids == [12]


def test_resume_uses_saved_schedule_and_requires_explicit_limit(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(batch, "OUTPUT", tmp_path)
    state = batch.load_state(tmp_path / "unused", dict(include=[], jobs=batch.plan(2, 3000)))
    batch.save(tmp_path / "diversity_batch_trial_state.json", state)
    args = ["--batch", "trial", "--resume", "--plan"]
    with pytest.raises(SystemExit):
        batch.main(args)
    batch.main(args + ["--limit", "1"])
    assert "3008" in capsys.readouterr().out


def test_compare_handlers_separates_missing_inputs_from_rule_matches():
    case = dict(truth="code error", service="inventory-lab-2", incident=7,
                match=True, rule_hypothesis="code error", stored_inputs=56)
    other = dict(case, service="shipping-lab-4", incident=8, match=False, rule_hypothesis=None, stored_inputs=0)
    pair = batch.paired_results([case, other])["code error"]
    assert pair["inventory"]["rule_matches"] == 1
    assert pair["shipping"] == dict(injections=1, detected=1, rule_matches=0, rule_withheld=1, stored=0)


def test_batch_counts_missed_incidents_and_out_of_range_features_separately(tmp_path, monkeypatch):
    monkeypatch.setattr(batch, "OUTPUT", tmp_path)
    case = dict(truth="SQLite delay", service="inventory-lab-3", incident=7,
                resolution_seconds=10, match=False, rule_hypothesis=None, stored_inputs=0,
                model=dict(status="outside_training_range", features=["mean", "peak"]))
    missed = dict(case, incident=None, resolution_seconds=None, model=dict(status="not_detected"))

    def evaluate(run, fetch):
        return {"results": [case if run == "a" else missed]}, []

    monkeypatch.setattr(batch, "evaluate_run", evaluate)
    summary = batch.combine(["a", "b"], "pair")
    assert summary["injected"] == 2
    assert summary["detected"] == summary["resolved"] == summary["rule_withheld"] == 1
    assert summary["outside_range_by_feature"] == {"mean": 1, "peak": 1}
    assert summary["model_statuses"]["not_detected"] == 1
    assert summary["split_groups"] == 0
