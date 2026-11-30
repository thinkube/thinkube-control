# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: Apache-2.0
"""A run compared with its reference run: refused unless both read the same samples at each step, and the two
training losses on the steps both logged, by window."""
from types import SimpleNamespace

import pytest

from app.core.security import get_current_user
from app.models.forge import Run
from app.services import mlflow, reference


def plan(batch=4, steps=26697, task="choice"):
    decisions = [{"name": "length", "value": steps}]
    decisions.append({"name": "tokens_per_update", "value": batch} if task == "tagging"
                     else {"name": "effective_batch", "value": batch})
    return {"task": task, "decisions": decisions}


def run(name, rows=106785, epochs=1, kind="finetune", progress_plan=None, **plan_args):
    return SimpleNamespace(id=f"{name}0000000-uuid", name=name, kind=kind, job={"epochs": epochs}, dataset={"train": {"rows": rows}},
                           plan=plan(**plan_args), progress={"plan": progress_plan} if progress_plan else None)


def test_runs_that_read_the_same_samples_at_each_step_are_comparable():
    assert reference.differences(run("a"), run("b")) == []


# The datasets may differ; what counts is how many samples each step reads
def test_each_difference_is_named_with_both_values():
    found = reference.differences(run("a", batch=4, rows=106785), run("b", batch=8, rows=53172, steps=6647))
    assert "samples per update: 4 in a (a0000000), 8 in b (b0000000)" in found
    assert "training rows: 106785 in a (a0000000), 53172 in b (b0000000)" in found
    assert "planned steps: 26697 in a (a0000000), 6647 in b (b0000000)" in found
    assert reference.differences(run("a", epochs=1), run("b", epochs=2)) == ["epochs: 1 in a (a0000000), 2 in b (b0000000)"]


def test_a_tagging_run_is_not_comparable_with_a_choice_run():
    found = reference.differences(run("a"), run("t", task="tagging"))
    assert "task: choice in a (a0000000), tagging in t (t0000000)" in found


def test_the_trainings_own_plan_counts_once_it_trains():
    trained = run("a", progress_plan=plan(batch=8))
    assert reference.differences(trained, run("b")) == ["samples per update: 8 in a (a0000000), 4 in b (b0000000)"]


def test_a_run_without_a_plan_or_a_task_run_is_not_comparable():
    unplanned = run("a")
    unplanned.plan = None
    assert reference.differences(unplanned, run("b")) == ["a (a0000000) has no plan yet: its samples per update are not known"]
    assert reference.differences(run("b"), run("m", kind="task")) == ["m (m0000000) is a task run: it trains no loss to compare"]


def points(values, first=1):
    return [{"step": first + i, "value": v} for i, v in enumerate(values)]


def test_windows_means_differences_and_shares_on_the_common_steps():
    # Five common steps (3 to 7); this run is lower on three, higher on one, equal on one
    found = reference.compare(points([1.0, 1.0, 0.5, 0.5, 0.5, 2.0, 1.0]),
                              points([9.0, 1.0, 1.0, 1.0, 1.0, 1.0], first=3), window=4)
    assert found["common_steps"] == 5 and found["steps"] == 7 and found["reference_steps"] == 6
    assert found["windows"] == [
        {"from": 1, "to": 4, "steps": 2, "mean": 0.5, "reference_mean": 5.0, "difference": -4.5},
        {"from": 5, "to": 8, "steps": 3, "mean": pytest.approx((0.5 + 2.0 + 1.0) / 3),
         "reference_mean": 1.0, "difference": pytest.approx((0.5 + 2.0 + 1.0) / 3 - 1.0)},
    ]
    assert found["lower_share"] == pytest.approx(3 / 5)
    assert found["higher_share"] == pytest.approx(1 / 5)
    assert found["equal_share"] == pytest.approx(1 / 5)
    assert found["mean_difference"] == pytest.approx(((0.5 - 9) + (0.5 - 1) + (0.5 - 1) + (2 - 1) + 0) / 5)


def test_no_common_step_compares_nothing():
    found = reference.compare(points([1.0]), [], window=100)
    assert found["common_steps"] == 0 and found["windows"] == [] and found["lower_share"] is None


# The API

@pytest.fixture
def api(client, mock_user, test_db, monkeypatch):
    async def user():
        return mock_user
    client.app.dependency_overrides[get_current_user] = user
    client.headers["Authorization"] = "Bearer token"
    client.losses = {}

    async def metric(forge_run_id, name):
        assert name == "loss"
        return client.losses.get(forge_run_id)

    monkeypatch.setattr(mlflow, "metric", metric)
    client.db = test_db
    return client


def stored(db, name, batch=4, rows=106785):
    row = Run(name=name, node="tkamd2", status="running", created_by="thinkube", kind="finetune",
              job={"epochs": 1}, dataset={"train": {"rows": rows}}, plan=plan(batch=batch))
    db.add(row)
    db.commit()
    return row


def test_a_reference_is_set_shown_compared_and_removed(api):
    a, b = stored(api.db, "a"), stored(api.db, "b")
    answer = api.put(f"/api/v1/runs/{a.id}/reference", json={"reference_run_id": b.id})
    assert answer.status_code == 200, answer.text
    assert answer.json()["reference_run_id"] == b.id

    api.losses = {a.id: points([1.0, 0.5]), b.id: points([1.0, 1.0])}
    found = api.get(f"/api/v1/runs/{a.id}/reference", params={"window": 100}).json()
    assert found["reference"] == {"id": b.id, "name": "b", "status": "running"}
    assert found["windows"] == [{"from": 1, "to": 100, "steps": 2, "mean": 0.75, "reference_mean": 1.0,
                                 "difference": -0.25}]
    assert found["lower_share"] == 0.5

    assert api.put(f"/api/v1/runs/{a.id}/reference", json={"reference_run_id": None}).json()["reference_run_id"] is None
    assert api.get(f"/api/v1/runs/{a.id}/reference").status_code == 404


def test_a_reference_that_reads_other_samples_is_refused(api):
    a, b = stored(api.db, "a", batch=4), stored(api.db, "b", batch=8)
    answer = api.put(f"/api/v1/runs/{a.id}/reference", json={"reference_run_id": b.id})
    assert answer.status_code == 409
    assert f"samples per update: 4 in a ({a.id[:8]}), 8 in b ({b.id[:8]})" in answer.json()["detail"]
    api.db.refresh(a)
    assert a.reference_run_id is None


def test_a_run_is_not_its_own_reference_and_an_unknown_one_is_not_found(api):
    a = stored(api.db, "a")
    assert api.put(f"/api/v1/runs/{a.id}/reference", json={"reference_run_id": a.id}).status_code == 422
    assert api.put(f"/api/v1/runs/{a.id}/reference", json={"reference_run_id": "nope"}).status_code == 404


# A plan made again after the reference was chosen can change what a step reads
def test_the_comparison_checks_the_pair_again(api):
    a, b = stored(api.db, "a"), stored(api.db, "b")
    assert api.put(f"/api/v1/runs/{a.id}/reference", json={"reference_run_id": b.id}).status_code == 200
    b.plan = plan(batch=8)
    api.db.commit()
    answer = api.get(f"/api/v1/runs/{a.id}/reference")
    assert answer.status_code == 409 and "samples per update" in answer.json()["detail"]


# The evaluation losses by group

def evaluated(name, set_id="e1", version=1, split="train", group_column="group"):
    found = run(name)
    found.evaluation = {"dataset": {"id": set_id, "version": version, "split": split, "group_column": group_column}}
    return found


def test_evaluation_losses_are_compared_only_on_the_same_set():
    assert reference.evaluation_differences(evaluated("a"), evaluated("b")) == []
    assert reference.evaluation_differences(evaluated("a"), evaluated("b", version=2)) == [
        "evaluation set version: 1 in a (a0000000), 2 in b (b0000000)"]
    plain = run("c")
    plain.evaluation = {"split": "test"}
    assert reference.evaluation_differences(evaluated("a"), plain) == [
        "c (c0000000) evaluates on no evaluation set apart from its dataset"]


def test_evaluation_losses_are_compared_at_the_steps_both_evaluated():
    found = reference.at_common_steps([{"step": 500, "value": 1.0}, {"step": 1000, "value": 0.5}],
                                      [{"step": 1000, "value": 0.75}, {"step": 2000, "value": 0.25}])
    assert found == [{"step": 1000, "value": 0.5, "reference_value": 0.75, "difference": -0.25}]


def test_the_comparison_has_each_evaluation_groups_loss_on_one_set(api, monkeypatch):
    a, b = stored(api.db, "a"), stored(api.db, "b")
    for row in (a, b):
        row.evaluation = {"dataset": {"id": "e1", "version": 1, "split": "train", "group_column": "group"}}
    api.db.commit()
    assert api.put(f"/api/v1/runs/{a.id}/reference", json={"reference_run_id": b.id}).status_code == 200
    api.losses = {a.id: points([1.0]), b.id: points([1.0])}
    evaluations = {
        a.id: {"eval_loss": [{"step": 500, "value": 0.9}], "eval_loss/who_": [{"step": 500, "value": 0.8}],
               "eval_loss/new": [{"step": 500, "value": 2.0}]},
        b.id: {"eval_loss": [{"step": 500, "value": 1.0}], "eval_loss/who_": [{"step": 500, "value": 0.6}]},
    }

    async def metrics_named(forge_run_id, prefix):
        assert prefix == "eval_loss"
        return evaluations[forge_run_id]

    monkeypatch.setattr(mlflow, "metrics_named", metrics_named)
    found = api.get(f"/api/v1/runs/{a.id}/reference").json()["evaluation"]
    assert found["differences"] == []
    assert found["loss"] == [{"step": 500, "value": 0.9, "reference_value": 1.0, "difference": pytest.approx(-0.1)}]
    # A group only one run evaluated is not compared
    assert list(found["groups"]) == ["who_"]
    assert found["groups"]["who_"][0]["difference"] == pytest.approx(0.2)
