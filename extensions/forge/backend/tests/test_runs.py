# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: Apache-2.0

"""The Meep² job Forge builds, and the notebook job it asks Control for: the
plan or the training, its parameters and the catalogue entry of the model it
registers."""

import pytest

from app.models.forge import Run
from app.services import runs

BASE = {"id": "BSC-LT/salamandraTA-2b-instruct", "name": "SalamandraTA 2B", "params_b": 2.25,
        "active_params_b": None, "context_length": 8192, "reasoning_format": None, "tool_use": False,
        "license": "apache-2.0"}

# tkspark's choices, as Control's /jupyterhub/config lists them
CHOICES = {"memory_gb": [2, 4, 8, 16, 32, 48, 64, 96], "cpu_cores": [1, 2, 4, 6, 8, 12, 16], "gpus": [0, 1, 2]}

TRAINING = {
    "id": "d1", "name": "ca", "version": 1, "format": "text", "mapping": {"kind": "text", "columns": {"text": "t"}},
    "splits": [{"name": "train", "rows": 2, "bytes": 1, "path": "artifacts/3/r/artifacts/data/train.parquet"},
               {"name": "test", "rows": 1, "bytes": 1, "path": "artifacts/3/r/artifacts/data/test.parquet"}],
}


def a_run(register=True, job=None):
    return Run(id="r1", name="Catalan support", dataset_id="d1", dataset_version=1, base_model=BASE["id"], method="qlora",
               job=job or runs.meepsquared_job("qlora", 1000, None, {}), node="tkspark", register=register,
               model_id="forge/catalan-support" if register else None, status="planning", created_by="u",
               dataset=runs.dataset_for_run(TRAINING, "train", None),
               preprocess={"node": "tkamd2", "job_id": "j0", "key": "k1", "folder": "/home/u/preprocessed/k1",
                           "found": False},
               mlflow_experiment_id="5", mlflow_run_id="m1")


def test_every_cell_of_the_notebook_is_python():
    cells = runs.notebook()["cells"]
    assert [c["source"].splitlines()[0] for c in cells] == [
        "# %% Run", "# %% Dataset: the rows as Meep²'s examples, by the dataset's mapping",
        "# %% Milestones: the evaluation set's rows as Meep² answers them, and the scorer that sends each group's "
        "answers",
        "# %% Job: the model from the cluster's mirror, the data, and the job Forge decided",
        "# %% Preprocess: the data tokenized, checked and cut once, into a folder keyed by what made it",
        "# %% Revise: the plan from an earlier plan's measurements, or Meep²'s reason they do not hold",
        "# %% Plan: what Meep² will do on this node, and why",
        "# %% Train: Meep² in its own process, its status sent to Forge while it runs",
        "# %% Register: merge the adapter and publish the model for the LLM Gateway"]
    for cell in cells:
        compile(cell["source"], "cell", "exec")


def test_the_training_runs_meepsquared_with_a_status_file_and_a_stop_file():
    train = runs.notebook()["cells"][7]["source"]
    assert '"--status-file", STATUS, "--stop-file", STOP' in train
    assert 'RESUME = interrupted_again(lambda: any(OUT.glob("checkpoint-*")))' in train
    assert '["--resume"] if RESUME' in train


def test_a_refused_upload_is_made_again_and_a_renewed_token_waits_before_it_is_used():
    cells = runs.notebook()["cells"]
    run, train = cells[0]["source"], cells[7]["source"]
    assert "if code == 401:" in run and "if refused == attempts:" in run
    assert "except (requests.exceptions.ConnectionError, requests.exceptions.Timeout, MlflowException) as e:" in run
    assert "if outage == outage_attempts:\n            raise failure" in run
    assert 'token = tkm.get_mlflow_token()\n        time.sleep(2)\n        os.environ["MLFLOW_TRACKING_TOKEN"] = token' in train


def test_a_plan_or_training_on_several_gpus_is_launched_with_torchrun():
    cells = runs.notebook()["cells"]
    plan, train = cells[6]["source"], cells[7]["source"]
    assert 'GPUS = JOB.get("gpus", 1)' in plan
    assert '"-m", "torch.distributed.run", "--standalone", f"--nproc_per_node={GPUS}"' in plan
    assert "launch(PLAN_LAUNCH, JOB_FILE, PLAN_FILE" in plan and "launch(LAUNCH, \"train\", JOB_FILE" in train
    assert "COMPLETED, PAUSED = 0, 75" in train


def test_the_notebook_runs_on_the_meepsquared_kernel():
    assert runs.notebook()["metadata"]["kernelspec"]["name"] == "meepsquared"


def test_a_job_names_steps_or_epochs_and_leaves_the_rest_to_auto_mode():
    assert runs.meepsquared_job("lora", 500, None, {}) == {"task": "sft", "method": "lora", "report_to": "mlflow", "steps": 500}
    assert runs.meepsquared_job("qlora", None, 2, {})["epochs"] == 2
    with pytest.raises(ValueError, match="one of them"):
        runs.meepsquared_job("lora", 500, 1, {})
    with pytest.raises(ValueError, match="one of them"):
        runs.meepsquared_job("lora", None, None, {})
    assert runs.meepsquared_job("fp8", 10, None, {})["method"] == "fp8"
    with pytest.raises(ValueError, match="method"):
        runs.meepsquared_job("fp4", 10, None, {})


def test_a_decision_a_person_sets_goes_to_meepsquareds_recipe_or_overrides():
    job = runs.meepsquared_job("lora", 100, None, {"rank": 32, "learning_rate": 2e-4, "checkpointed_layers": 8,
                                             "compile_layers": False})
    assert job["recipe"] == {"rank": 32, "learning_rate": 2e-4}
    assert job["overrides"] == {"checkpointed_layers": 8, "compile_layers": False}
    assert runs.chosen_decisions(job) == {"rank": 32, "learning_rate": 2e-4, "checkpointed_layers": 8,
                                          "compile_layers": False}


def test_a_decision_meepsquared_does_not_take_is_named():
    with pytest.raises(ValueError, match="generations"):
        runs.meepsquared_job("lora", 100, None, {"generations": 8})
    with pytest.raises(ValueError, match="rank"):
        runs.meepsquared_job("lora", 100, None, {"rank": {"r": 1}})


def test_a_plan_job_asks_for_the_plan_and_registers_nothing():
    request = runs.job_request(a_run(), BASE, "plan", CHOICES)
    p = request["parameters"]
    assert (p["mode"], p["register"], p["catalog_entry"]) == ("plan", False, None)
    assert "resume" not in p
    assert p["preprocessed"] == "/home/u/preprocessed/k1"
    assert (request["node"], request["gpus"], request["kernel_name"]) == ("tkspark", 1, "meepsquared")
    assert request["cell_timeout_seconds"] == runs.PLAN_CELL_SECONDS


# As Control's /jupyterhub/config lists them on this cluster
NODES = {"tkspark": {**CHOICES, "gpus": [0, 1]},
         "tkamd1": {"memory_gb": [2, 4, 8, 16, 32, 48], "cpu_cores": [1, 2, 4, 6, 8, 12, 16], "gpus": [0]},
         "tkamd2": {"memory_gb": [2, 4, 8, 16, 32, 48, 64, 96], "cpu_cores": [1, 2, 4, 6, 8, 12, 16, 24, 32],
                    "gpus": [0, 1, 2]}}


def test_the_data_is_preprocessed_on_the_gpu_node_with_the_most_cores_other_than_the_runs():
    assert runs.preprocess_node(NODES, "tkspark") == "tkamd2"
    # tkamd1 has no GPU, so no copy of Meep²'s venv: tkspark
    assert runs.preprocess_node(NODES, "tkamd2") == "tkspark"
    # tkspark and tkamd3 offer 16 cores alike: tkamd3, of fewer GPUs
    tkamd3 = {"memory_gb": [2, 4, 8], "cpu_cores": [1, 2, 4, 8, 16], "gpus": [0, 1]}
    spark2 = {**CHOICES, "gpus": [0, 1, 2]}
    assert runs.preprocess_node({**NODES, "tkspark": spark2, "tkamd3": tkamd3}, "tkamd2") == "tkamd3"
    assert runs.preprocess_node({"tkspark": CHOICES}, "tkspark") == "tkspark"
    # The run's node when no other node has a GPU
    assert runs.preprocess_node({k: NODES[k] for k in ("tkamd1", "tkamd2")}, "tkamd2") == "tkamd2"


def test_the_nodes_tried_for_preprocessing_end_with_the_runs_own():
    assert runs.preprocess_nodes(NODES, "tkspark") == ["tkamd2", "tkspark"]
    tkamd3 = {"memory_gb": [2, 4, 8], "cpu_cores": [1, 2, 4, 8, 16], "gpus": [0, 1]}
    assert runs.preprocess_nodes({**NODES, "tkamd3": tkamd3}, "tkspark") == ["tkamd2", "tkamd3", "tkspark"]
    assert runs.preprocess_nodes({"tkspark": CHOICES}, "tkspark") == ["tkspark"]


def test_a_preprocessing_job_runs_on_the_cpu_node_with_its_cores_and_no_gpu():
    run = a_run()
    run.preprocess = None
    request = runs.job_request(run, None, "preprocess", NODES["tkamd2"], node="tkamd2")
    p = request["parameters"]
    assert (p["mode"], p["preprocessed"], p["register"], p["catalog_entry"]) == ("preprocess", None, False, None)
    assert p["dataset"]["train"]["path"] == "artifacts/3/r/artifacts/data/train.parquet"
    # 32 cores of about 1 GiB each and 8 more: 40 GiB, raised to tkamd2's choice of 48
    assert (request["node"], request["gpus"], request["cpu_cores"], request["memory_gb"]) == ("tkamd2", 0, 32, 48)
    assert (request["reserve_memory"], request["cell_timeout_seconds"]) == (False, runs.PREPROCESS_CELL_SECONDS)
    with pytest.raises(ValueError, match="names its node"):
        runs.job_request(run, None, "preprocess", NODES["tkamd2"])
    # A plan or training job reads the preprocessed data, and is refused without it
    with pytest.raises(ValueError, match="has not been preprocessed"):
        runs.job_request(run, BASE, "plan", CHOICES)


def test_a_choice_run_on_two_gpus_plans_and_trains_on_both():
    run = a_run(job=runs.meepsquared_job("qlora", 1000, None, {"gpus": 2}, task="choice"))
    assert run.job["gpus"] == 2 and runs.chosen_decisions(run.job) == {"gpus": 2}
    plan = runs.job_request(run, BASE, "plan", CHOICES)
    # The model loaded once in each of the two processes
    assert (plan["gpus"], plan["memory_gb"]) == (2, runs.allowed_memory(2 * runs.plan_memory_gb(BASE),
                                                                        CHOICES["memory_gb"], "tkspark"))
    run.plan = {"decisions": [], "memory_request_bytes": 40 * 2**30}
    train = runs.job_request(run, BASE, "train", CHOICES)
    assert (train["gpus"], train["memory_gb"], train["parameters"]["job"]["gpus"]) == (2, 48, 2)
    run.job = {**run.job, "gpus": 3}
    with pytest.raises(ValueError, match=r"gpus 3, and a job on tkspark takes one of \[1, 2\] GPUs"):
        runs.job_request(run, BASE, "train", CHOICES)
    with pytest.raises(ValueError, match="gpus is a choice run's"):
        runs.meepsquared_job("qlora", 1000, None, {"gpus": 2})


def test_a_training_job_carries_its_job_its_files_and_its_catalogue_entry():
    run = a_run()
    run.plan = {"decisions": [], "memory_request_bytes": 38 * 2**30}
    request = runs.job_request(run, BASE, "train", CHOICES)
    p = request["parameters"]
    assert p["job"] == {"task": "sft", "method": "qlora", "report_to": "mlflow", "steps": 1000}
    assert p["stop_file"] == "artifacts/5/m1/artifacts/forge/stop"
    assert (p["mlflow_run_id"], p["mode"]) == ("m1", "train")
    assert p["dataset"]["train"]["path"] == "artifacts/3/r/artifacts/data/train.parquet"
    entry = p["catalog_entry"]
    assert entry["id"] == entry["serving_name"] == "forge/catalan-support"
    assert (entry["server_type"], entry["quantization"], entry["is_finetuned"]) == (["vllm"], "BF16", True)
    # As Meep²'s plan asks
    assert (request["memory_gb"], request["reserve_memory"], request["cpu_cores"]) == (48, True, 8)
    assert request["cell_timeout_seconds"] == runs.TRAIN_CELL_SECONDS


def test_a_run_that_does_not_register_has_no_catalogue_entry():
    run = a_run(register=False)
    run.memory_gb = 32
    assert runs.job_request(run, BASE, "train", CHOICES)["parameters"]["catalog_entry"] is None


def test_a_plan_job_asks_for_the_base_models_weights_and_a_fixed_extra():
    assert runs.job_request(a_run(), BASE, "plan", CHOICES)["memory_gb"] == 16
    big = {**BASE, "params_b": 35}
    # 78 GiB, raised to the node's next memory choice
    assert runs.job_request(a_run(), big, "plan", CHOICES)["memory_gb"] == 96
    with pytest.raises(ValueError, match="params_b"):
        runs.plan_memory_gb({**BASE, "params_b": None})


def test_a_training_job_asks_for_the_memory_meepsquareds_plan_states():
    run = a_run()
    run.plan = {"memory_request_bytes": 40 * 2**30 + 1}
    assert runs.train_memory_gb(run) == 41 and runs.sized(run)
    run.plan = {"memory_request_bytes": None, "decisions": [
        {"name": "memory", "text": "not measured", "reason": "the model trained on the CPU"}]}
    assert not runs.sized(run)
    with pytest.raises(ValueError, match="not measured; the model trained on the CPU"):
        runs.job_request(run, BASE, "train", CHOICES)


def test_a_job_larger_than_the_nodes_largest_choice_is_refused():
    run = a_run()
    run.plan = {"memory_request_bytes": 100 * 2**30}
    with pytest.raises(ValueError, match="needs 100 GiB of memory and tkspark allows at most 96 GiB"):
        runs.job_request(run, BASE, "train", CHOICES)


def test_the_persons_memory_and_cores_are_used_as_given():
    run = a_run()
    run.memory_gb, run.cpu_cores = 64, 12
    request = runs.job_request(run, BASE, "train", CHOICES)
    assert (request["memory_gb"], request["cpu_cores"]) == (64, 12)


def test_a_split_the_dataset_does_not_have_is_named():
    with pytest.raises(ValueError, match="no split validation"):
        runs.dataset_for_run(TRAINING, "validation", None)
    with pytest.raises(ValueError, match="no split validation"):
        runs.dataset_for_run(TRAINING, "train", {"split": "validation"})


def test_the_model_id_comes_from_the_run_name():
    assert runs.model_id("Catalan support, v2!") == "forge/catalan-support-v2"
    with pytest.raises(ValueError):
        runs.model_id("¡¿!")


def test_the_time_left_comes_from_the_status_file_then_from_the_plan():
    run = a_run()
    run.plan = {"estimated_seconds": 7200}
    assert runs.remaining_seconds(run) == 7200
    run.progress = {"state": "paused", "step": 600, "total_steps": 1000, "seconds_per_step": 3.0}
    assert runs.remaining_seconds(run) == 1200
    # Paused after one step of a session: no measured time per step yet, the training's plan states one
    run.progress = {"state": "paused", "step": 601, "total_steps": 1000, "seconds_per_step": None,
                    "plan": {"seconds_per_step": 2.0}}
    assert runs.remaining_seconds(run) == 798
    # Planning: steps are 0 of 0 until the plan is made
    run.progress = {"state": "planning", "step": 0, "total_steps": 0, "seconds_per_step": None}
    assert runs.remaining_seconds(run) == 7200
    run.progress, run.plan = None, {"decisions": []}
    with pytest.raises(ValueError, match="estimated_seconds"):
        runs.remaining_seconds(run)


def test_an_export_converts_the_registered_model_without_a_gpu():
    request = runs.export_request(a_run(), BASE, "Q8_0", "tkamd2")
    for cell in request["notebook"]["cells"]:
        compile(cell["source"], "cell", "exec")
    assert (request["gpus"], request["node"], request["kernel_name"]) == (0, "tkamd2", "fine-tuning")
    entry = request["parameters"]["catalog_entry"]
    assert entry["id"] == entry["serving_name"] == "forge/catalan-support-gguf"
    assert (entry["server_type"], entry["quantization"]) == (["llama-cpp"], "Q8_0")
    assert request["parameters"]["source_model"] == "forge/catalan-support"


def test_an_export_to_another_quantization_is_refused():
    with pytest.raises(ValueError, match="Q8_0"):
        runs.export_request(a_run(), BASE, "Q4_K_M", "tkamd2")


def test_a_run_evaluates_on_a_split_or_a_held_out_share_never_both():
    assert runs.evaluation_of("test", 0) == {"split": "test"}
    assert runs.evaluation_of(None, 0.1) == {"holdout": 0.1}
    assert runs.evaluation_of(None, 0) is None
    with pytest.raises(ValueError, match="not on both"):
        runs.evaluation_of("test", 0.1)
    with pytest.raises(ValueError, match="at most 0.5"):
        runs.evaluation_of(None, 0.6)


def test_the_evaluation_split_is_never_the_training_split():
    with pytest.raises(ValueError, match="must not be the split"):
        runs.dataset_for_run(TRAINING, "train", {"split": "train"})
    dataset = runs.dataset_for_run(TRAINING, "train", {"split": "test"})
    assert dataset["eval"] == {"split": "test", "path": "artifacts/3/r/artifacts/data/test.parquet", "rows": 1}


def test_a_held_out_share_is_meepsquareds_eval_share_and_a_split_is_written_by_the_notebook():
    assert runs.meepsquared_job("lora", 100, None, {}, {"holdout": 0.05})["eval_share"] == 0.05
    by_split = runs.meepsquared_job("lora", 100, None, {"eval_every": 20}, {"split": "test"})
    assert "eval_share" not in by_split and by_split["eval_every"] == 20
    assert runs.chosen_decisions(by_split) == {"eval_every": 20}
    with pytest.raises(ValueError, match="for a run that evaluates"):
        runs.meepsquared_job("lora", 100, None, {"eval_every": 20}, None)
    job_cell = runs.notebook()["cells"][3]["source"]
    assert 'JOB["eval_data"] = str(EVAL)' in job_cell


def test_an_nvfp4_export_calibrates_on_the_runs_own_split_and_is_served_by_vllm():
    run = a_run()
    request = runs.nvfp4_request(run, BASE, "tkspark", 256)
    for cell in request["notebook"]["cells"]:
        compile(cell["source"], "cell", "exec")
    p = request["parameters"]
    assert (request["kernel_name"], request["gpus"], request["node"]) == ("nvfp4", 1, "tkspark")
    assert request["notebook"]["metadata"]["kernelspec"]["name"] == "nvfp4"
    assert (p["calibration_rows"], p["dataset"]["train"]["path"]) == (256, "artifacts/3/r/artifacts/data/train.parquet")
    assert (p["modelopt_version"], p["source_model"]) == ("0.47.0", "forge/catalan-support")
    entry = p["catalog_entry"]
    assert entry["id"] == entry["serving_name"] == "forge/catalan-support-nvfp4"
    assert (entry["server_type"], entry["quantization"], entry["is_finetuned"]) == (["vllm"], "NVFP4", True)
    assert request["memory_gb"] == 16


def test_nvfp4_is_computed_from_compute_capability_10():
    assert runs.nvfp4_capable("12.1") and runs.nvfp4_capable("10.0")
    assert not runs.nvfp4_capable("8.6") and not runs.nvfp4_capable("9.0") and not runs.nvfp4_capable(None)


EVAL_SET = {
    "id": "f1", "name": "flores-dev", "version": 2, "format": "messages",
    "mapping": {"kind": "prompt", "columns": {"prompt": "prompt", "completion": "completion"}},
    "splits": [{"name": "train", "rows": 400, "bytes": 1, "path": "artifacts/3/f/artifacts/data/train.parquet"}],
}
EVAL_COLUMNS = ["prompt", "completion", "direction", "source"]


def test_milestones_name_their_evaluation_set_its_columns_and_metrics():
    found = runs.milestones_of(0.02, EVAL_SET, EVAL_COLUMNS, "train", "direction", "source", ["chrf", "bleu"])
    assert found == {"every": 0.02, "metrics": ["chrf", "bleu"], "eval": {
        "id": "f1", "name": "flores-dev", "version": 2, "mapping": EVAL_SET["mapping"], "split": "train",
        "path": "artifacts/3/f/artifacts/data/train.parquet", "rows": 400, "group_column": "direction",
        "source_column": "source"}}
    assert runs.milestones_of(0.1, None, [], "train", None, None, []) == {"every": 0.1, "eval": None, "metrics": []}
    assert runs.milestones_of(None, None, [], "train", None, None, []) is None


@pytest.mark.parametrize("args,error", [
    ((None, EVAL_SET, EVAL_COLUMNS, "train", None, None, ["chrf"]), "give milestones.every"),
    ((0.1, TRAINING, ["t"], "train", None, None, ["chrf"]), "plain text"),
    ((0.1, EVAL_SET, EVAL_COLUMNS, "dev", None, None, ["chrf"]), "has no split dev"),
    ((0.1, EVAL_SET, EVAL_COLUMNS, "train", "lang", None, ["chrf"]), "group_column: .* has no column lang"),
    ((0.1, EVAL_SET, EVAL_COLUMNS, "train", None, "src", ["chrf"]), "source_column: .* has no column src"),
    ((0.1, EVAL_SET, EVAL_COLUMNS, "train", None, None, []), "milestones.metrics"),
])
def test_milestones_that_cannot_be_scored_are_refused(args, error):
    with pytest.raises(ValueError, match=error):
        runs.milestones_of(*args)


def test_milestones_go_to_meepsquareds_job_and_the_notebook_writes_their_rows_and_scorer():
    milestones = runs.milestones_of(0.02, EVAL_SET, EVAL_COLUMNS, "train", "direction", "source", ["chrf"])
    job = runs.meepsquared_job("lora", None, 1, {}, None, milestones)
    assert job["milestones"] == 0.02 and "milestone_eval" not in job
    run = a_run(job=job)
    run.milestones = milestones
    request = runs.job_request(run, BASE, "plan", CHOICES)
    assert request["parameters"]["milestones"] == milestones
    cell = runs.notebook()["cells"][2]["source"]
    assert "http://scoring.scoring.svc.cluster.local:8080/api/v1/text" in cell
    assert 'MILESTONE_FIELDS = {"milestone_eval": str(MILESTONE_ROWS), "milestone_scorer": f"{SCORER}:score"}' in cell


CHOICE_SET = {
    "id": "k1", "name": "jev-key", "version": 1, "format": "choice",
    "mapping": {"kind": "choice", "columns": {"prompt": "prompt", "candidates": "candidates", "right": "right"}},
    "splits": [{"name": "train", "rows": 201, "bytes": 1, "path": "artifacts/3/k/artifacts/data/train.parquet"}],
}
CHOICE_COLUMNS = ["prompt", "candidates", "right", "article"]


def test_a_choice_runs_milestones_count_right_answers_with_no_metrics_and_no_scorer():
    found = runs.milestones_of(0.1, CHOICE_SET, CHOICE_COLUMNS, "train", "article", None, [], "choice")
    assert found["metrics"] == [] and found["eval"]["mapping"]["kind"] == "choice"
    job = runs.meepsquared_job("qlora", None, 1, {}, None, found, "choice")
    assert job["task"] == "choice" and job["milestones"] == 0.1
    cell = runs.notebook()["cells"][2]["source"]
    assert 'MILESTONE_FIELDS = {"milestone_eval": str(MILESTONE_ROWS)}' in cell


@pytest.mark.parametrize("args,error", [
    ((0.1, CHOICE_SET, CHOICE_COLUMNS, "train", None, None, [], "sft"), "is for a run that trains on a choice"),
    ((0.1, EVAL_SET, EVAL_COLUMNS, "train", None, None, ["chrf"], "choice"), "need a choice set"),
    ((0.1, CHOICE_SET, CHOICE_COLUMNS, "train", None, None, ["chrf"], "choice"), "take no metrics"),
    ((0.1, {**CHOICE_SET, "mapping": {"kind": "choice", "columns": {"prompt": "p", "candidates": "c"}}},
      CHOICE_COLUMNS, "train", None, None, [], "choice"), "does not map the column right"),
])
def test_choice_milestones_that_cannot_be_counted_are_refused(args, error):
    with pytest.raises(ValueError, match=error):
        runs.milestones_of(*args)


def test_a_choice_job_trains_with_any_of_meepsquareds_methods():
    for method in runs.METHODS:
        job = runs.meepsquared_job(method, None, 1, {}, task="choice")
        assert (job["task"], job["method"]) == ("choice", method)


def test_the_time_left_counts_the_milestones_left():
    run = a_run()
    run.plan = {"decisions": [{"name": "milestones", "value": {"steps": [500, 1000], "generation_seconds": 300}}]}
    run.progress = {"state": "paused", "step": 600, "total_steps": 1000, "seconds_per_step": 3.0}
    assert runs.remaining_seconds(run) == 1200 + 300
    # Once one has been made, its measured seconds count
    run.progress["milestone_seconds"] = 400
    assert runs.remaining_seconds(run) == 1200 + 400


def test_a_run_in_a_slot_stops_before_a_milestone_that_would_end_after_the_slot():
    from datetime import datetime, timedelta, timezone

    now = datetime(2026, 10, 30, 6, 0, tzinfo=timezone.utc)
    run = a_run()
    run.plan = {"decisions": [{"name": "milestones", "value": {"steps": [100], "generation_seconds": 600}}]}
    run.progress = {"step": 97, "next_milestone": 100, "seconds_per_step": 10.0}
    # Due in 30 s, it would end 630 s from now: a slot ending in 5 minutes is passed
    assert runs.stops_before_milestone(run, now + timedelta(minutes=5), now, 45)
    # A slot that holds it, or ends before it falls due: no early stop
    assert not runs.stops_before_milestone(run, now + timedelta(minutes=20), now, 45)
    assert not runs.stops_before_milestone(run, now + timedelta(seconds=20), now, 45)
    # Too far ahead to ask yet, and too late: the step before the milestone's has ended
    run.progress = {"step": 50, "next_milestone": 100, "seconds_per_step": 10.0}
    assert not runs.stops_before_milestone(run, now + timedelta(minutes=9), now, 45)
    run.progress = {"step": 99, "next_milestone": 100, "seconds_per_step": 10.0}
    assert not runs.stops_before_milestone(run, now + timedelta(minutes=5), now, 45)



def test_a_job_without_the_persons_cores_gets_the_largest_choice_up_to_eight():
    assert runs.job_cores([1, 2, 4, 6, 8, 12, 16], "tkspark") == 8
    assert runs.job_cores([1, 2, 4, 6], "small") == 6
    with pytest.raises(ValueError, match="no CPU choice of 8 cores or fewer on odd"):
        runs.job_cores([12, 16], "odd")


def test_a_choice_run_starts_from_a_state_below_the_models_folder():
    job = runs.meepsquared_job("qlora", None, 1, {"head_only": 500, "choice_head": "set"}, task="choice",
                               start_from="forge/starts/jev-3000.pt")
    assert job["start_from"] == "forge/starts/jev-3000.pt"
    assert job["recipe"] == {"head_only": 500, "choice_head": "set"}
    moved = runs.meepsquared_job("qlora", None, 1, {}, task="choice",
                                 start_from="forge/953fbad5/output/checkpoint-1500")
    assert moved["start_from"] == "forge/953fbad5/output/checkpoint-1500"
    for wrong in ("/etc/jev.pt", "../jev.pt", "forge/starts/jev.bin", "forge/953fbad5/output",
                  "forge/953fbad5/output/checkpoint-last"):
        with pytest.raises(ValueError, match="start_from is a checkpoint folder or a .pt file"):
            runs.meepsquared_job("qlora", None, 1, {}, task="choice", start_from=wrong)
    with pytest.raises(ValueError, match="start_from is a choice run's"):
        runs.meepsquared_job("qlora", None, 1, {}, start_from="forge/starts/jev-3000.pt")


def test_a_choice_run_groups_its_loss_by_a_column_of_the_training_rows():
    job = runs.meepsquared_job("qlora", None, 1, {"train_group_column": "group"}, task="choice")
    assert job["recipe"] == {"train_group_column": "group"}
    # The notebook keeps that column in each training row it writes for Meep²
    assert 'found[group_column] = row[group_column]' in runs.MEEPSQUARED_SCRIPT.read_text()
    with pytest.raises(ValueError, match="train_group_column is a choice run's"):
        runs.meepsquared_job("qlora", None, 1, {"train_group_column": "group"})


def test_a_choice_runs_milestones_can_be_answered_on_other_weights():
    found = runs.milestones_of(0.1, CHOICE_SET, CHOICE_COLUMNS, "train", None, None, [], "choice", "qlora")
    assert found["weights"] == "qlora"
    job = runs.meepsquared_job("nvfp4", None, 1, {}, None, found, "choice")
    assert (job["method"], job["milestone_weights"]) == ("nvfp4", "qlora")
    assert "milestone_weights" not in runs.meepsquared_job(
        "nvfp4", None, 1, {}, None, runs.milestones_of(0.1, CHOICE_SET, CHOICE_COLUMNS, "train", None, None, [],
                                                     "choice"), "choice")
    with pytest.raises(ValueError, match="give a choice evaluation set"):
        runs.milestones_of(0.1, None, [], "train", None, None, [], "choice", "qlora")
    with pytest.raises(ValueError, match="milestones.weights is one of"):
        runs.milestones_of(0.1, CHOICE_SET, CHOICE_COLUMNS, "train", None, None, [], "choice", "int8")


def test_a_choice_run_takes_the_heads_options_and_its_rows_keep_their_none_candidate():
    job = runs.meepsquared_job("nvfp4", None, 1, {"set_layers": 2, "none_output": True}, task="choice")
    assert job["recipe"] == {"set_layers": 2, "none_output": True}
    source = "".join(cell["source"] for cell in runs.notebook()["cells"])
    assert 'found["none"] = int(row[cols["none"]])' in source


def test_milestones_at_growing_distances_reach_meepsquared():
    found = runs.milestones_of(0.01, None, [], "train", None, None, [], growth=1.5)
    assert found == {"every": 0.01, "eval": None, "metrics": [], "growth": 1.5}
    assert runs.meepsquared_job("lora", None, 1, {}, None, found)["milestone_growth"] == 1.5
    assert "milestone_growth" not in runs.meepsquared_job("lora", None, 1, {}, None,
                                                          runs.milestones_of(0.01, None, [], "train", None, None, []))
    with pytest.raises(ValueError, match="growth is above 1"):
        runs.milestones_of(0.01, None, [], "train", None, None, [], growth=1.0)


def test_a_dataset_of_words_trains_a_tagger_and_parser():
    assert runs.task_of("words") == "tagging"
    assert runs.task_of("choice") == "choice"
    assert runs.task_of("messages") == "sft"


def test_a_tagging_job_trains_bottleneck_adapters_with_meepsquareds_tagging_recipe():
    job = runs.meepsquared_job("bottleneck", None, 20, {"bottleneck": 256, "tokens_per_update": 4096,
                                                        "learning_rate": 5e-4, "keep": "best"}, task="tagging")
    assert job == {"task": "tagging", "method": "bottleneck", "report_to": "mlflow", "epochs": 20,
                   "recipe": {"bottleneck": 256, "tokens_per_update": 4096, "learning_rate": 5e-4, "keep": "best"}}
    assert runs.meepsquared_job("lora", None, 2, {}, task="tagging")["method"] == "lora"


def test_a_tagging_job_takes_the_tagging_methods_and_a_language_model_job_does_not():
    with pytest.raises(ValueError, match="tagging run's method"):
        runs.meepsquared_job("qlora", None, 2, {}, task="tagging")
    with pytest.raises(ValueError, match="sft run's method"):
        runs.meepsquared_job("bottleneck", None, 2, {})


def test_a_tagging_job_is_scored_every_epoch_and_has_no_milestones():
    with pytest.raises(ValueError, match="every epoch"):
        runs.milestones_of(0.1, None, [], "dev", None, None, [], task="tagging")
    with pytest.raises(ValueError, match="every epoch"):
        runs.meepsquared_job("bottleneck", None, 2, {"eval_every": 100}, {"split": "dev"}, task="tagging")


# A choice run's evaluation set apart from its dataset, its loss by group

SCORED_SET = {**CHOICE_SET, "id": "s1", "name": "third-milestones",
              "mapping": {"kind": "choice", "columns": {**CHOICE_SET["mapping"]["columns"], "target": "target"}}}


def test_a_choice_run_evaluates_on_another_set_by_group():
    found = runs.evaluation_set(SCORED_SET, CHOICE_COLUMNS + ["group"], "train", "group")
    assert (found["name"], found["split"], found["rows"], found["group_column"]) == ("third-milestones", "train", 201,
                                                                                     "group")
    assert found["mapping"] == SCORED_SET["mapping"]
    evaluation = runs.evaluation_of(None, 0, found)
    assert evaluation == {"dataset": found}
    # The notebook writes the set's rows as the job's eval_data, by the set's own mapping and with each row's group
    assert runs.dataset_for_run(TRAINING, "train", evaluation)["eval"] == found
    job = runs.meepsquared_job("qlora", 1000, None, {"eval_every": 500}, evaluation, task="choice")
    assert job["eval_every"] == 500 and "eval_share" not in job
    script = runs.MEEPSQUARED_SCRIPT.read_text()
    assert 'found["group"] = str(row[part["group_column"]])' in script
    assert 'part.get("mapping", D["mapping"])' in script


def test_an_evaluation_set_needs_targets_its_split_and_its_group_column():
    with pytest.raises(ValueError, match="must be a choice set that maps the column target"):
        runs.evaluation_set(CHOICE_SET, CHOICE_COLUMNS, "train", None)
    with pytest.raises(ValueError, match="has no split test"):
        runs.evaluation_set(SCORED_SET, CHOICE_COLUMNS, "test", None)
    with pytest.raises(ValueError, match="eval_group_column: the evaluation set third-milestones has no column kind"):
        runs.evaluation_set(SCORED_SET, CHOICE_COLUMNS, "train", "kind")
    found = runs.evaluation_set(SCORED_SET, CHOICE_COLUMNS, "train", None)
    with pytest.raises(ValueError, match="not on both"):
        runs.evaluation_of(None, 0.1, found)
    with pytest.raises(ValueError, match="an evaluation set apart from the run's dataset is a choice run's"):
        runs.meepsquared_job("qlora", 1000, None, {}, {"dataset": found})


def test_a_choice_run_sets_the_padded_tokens_of_a_forward_pass():
    job = runs.meepsquared_job("qlora", None, 1, {"pass_tokens": 4096, "candidates_per_pass": 4}, task="choice")
    assert job["overrides"] == {"pass_tokens": 4096} and job["recipe"] == {"candidates_per_pass": 4}


def test_a_scoring_answers_a_choice_split_that_maps_right_on_the_gpus_asked_for():
    with pytest.raises(ValueError, match="must be a choice set that maps the column right"):
        runs.scoring_set(EVAL_SET, EVAL_COLUMNS, "train", None)
    with pytest.raises(ValueError, match="has no split test"):
        runs.scoring_set(CHOICE_SET, CHOICE_COLUMNS, "test", None)
    with pytest.raises(ValueError, match="group_column: jev-key has no column kind"):
        runs.scoring_set(CHOICE_SET, CHOICE_COLUMNS, "train", "kind")
    scored = runs.scoring_set(CHOICE_SET, CHOICE_COLUMNS, "train", "article")
    assert (scored["rows"], scored["group_column"]) == (201, "article")
    request = runs.score_request(a_run(), BASE, scored, 2, "tkspark")
    for cell in request["notebook"]["cells"]:
        compile(cell["source"], "cell", "exec")
    p = request["parameters"]
    assert (request["kernel_name"], request["gpus"], request["node"]) == ("meepsquared", 1, "tkspark")
    assert (p["number"], p["scores_file"], p["set"]["path"]) == (2, "scores-2.json",
                                                                 "artifacts/3/k/artifacts/data/train.parquet")
    assert request["memory_gb"] == runs.plan_memory_gb(BASE)
    assert p["gpus"] == 1
    two = runs.score_request(a_run(), BASE, scored, 3, "tkamd2", gpus=2)
    assert (two["gpus"], two["parameters"]["gpus"], two["memory_gb"]) == (2, 2, 2 * runs.plan_memory_gb(BASE))
