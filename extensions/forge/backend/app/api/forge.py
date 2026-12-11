# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: Apache-2.0

"""Forge's API: the models that can be fine-tuned, the GPU nodes, datasets,
runs with their progress and their model, the training queue and its slots."""

import uuid
import re
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from jinja2 import TemplateError
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import User, get_current_user, oauth2_scheme
from app.db.session import get_db
from app.models.forge import Run, Slot, WorkerCredential
from app.services import (chat_template, control, datasets, gateway, mlflow, reference, runfiles, runs,
                          scheduled, slots, worker)

router = APIRouter()


def _control_failed(e: control.ControlError) -> HTTPException:
    return HTTPException(status_code=e.status if 400 <= e.status < 500 else 502, detail=e.detail)


def _datasets_failed(e: datasets.DatasetsError) -> HTTPException:
    return HTTPException(status_code=e.status if 400 <= e.status < 500 else 502, detail=e.detail)


async def _catalog(token: str) -> List[Dict[str, Any]]:
    try:
        return (await control.catalog(token))["models"]
    except control.ControlError as e:
        raise _control_failed(e)


def trainable(model: Dict[str, Any], task: str = "sft") -> bool:
    """For SFT and choice runs, a mirrored text model in 16-bit weights, which LoRA and QLoRA train. For a tagging
    run, a mirrored pretrained encoder (the catalogue's task fill-mask, such as XLM-RoBERTa), which Meep² freezes
    and trains through adapters."""
    if not model.get("is_downloaded") or model.get("is_finetuned"):
        return False
    if task == "tagging":
        return model.get("task") == "fill-mask"
    return model.get("task") == "text-generation" and model.get("quantization") == "BF16"


def trains(model: Dict[str, Any]) -> List[str]:
    """The tasks a run on this base model can train."""
    if trainable(model):
        return ["sft", "choice"]
    return ["tagging"] if trainable(model, "tagging") else []


@router.get("/models", operation_id="forge_list_models")
async def list_models(user: User = Depends(get_current_user), token: str = Depends(oauth2_scheme)):
    """The models Forge can fine-tune: the mirrored BF16 text models of the catalogue (SFT and choice runs) and the
    mirrored encoders (tagging runs), each with `trains`, the tasks a run on it can train."""
    return [{**m, "trains": trains(m)} for m in await _catalog(token) if trains(m)]


@router.get("/nodes", operation_id="forge_list_nodes")
async def list_nodes(user: User = Depends(get_current_user), token: str = Depends(oauth2_scheme)):
    """The nodes with GPUs, with their memory and the models loaded on them."""
    try:
        status = await control.gpu_status(token)
    except control.ControlError as e:
        raise _control_failed(e)
    return [
        {
            "name": n["name"],
            "gpu_count": n["gpu_count"],
            "total_memory_gb": n["total_memory_gb"],
            "ai_remaining_gb": n.get("ai_remaining_gb"),
            "loaded_models": [a["model_id"] for a in n.get("allocations", [])],
            "compute_capability": n.get("compute_capability"),
            "nvfp4": runs.nvfp4_capable(n.get("compute_capability")),
        }
        for n in status["nodes"] if n["gpu_count"] > 0
    ]


# --- Datasets ------------------------------------------------------------

@router.get("/datasets", operation_id="forge_list_datasets")
async def list_datasets(user: User = Depends(get_current_user), token: str = Depends(oauth2_scheme)):
    """The datasets of the Datasets extension a run can train on."""
    try:
        return await datasets.trainable(token)
    except datasets.DatasetsError as e:
        raise _datasets_failed(e)


@router.get("/datasets/{dataset_id}/versions", operation_id="forge_list_dataset_versions")
async def list_dataset_versions(dataset_id: str, user: User = Depends(get_current_user),
                                token: str = Depends(oauth2_scheme)):
    """The versions of a dataset a run can train on, the newest first."""
    try:
        return await datasets.versions(token, dataset_id)
    except datasets.DatasetsError as e:
        raise _datasets_failed(e)


@router.get("/datasets/{dataset_id}/preview", operation_id="forge_preview_example")
async def preview(dataset_id: str, model: str, version: int, split: str = "train",
                  user: User = Depends(get_current_user), token: str = Depends(oauth2_scheme)):
    """The first example of a split of a version as the base model trains on it: through its chat template, or as text."""
    try:
        example = await datasets.first_example(token, dataset_id, version, split)
    except datasets.DatasetsError as e:
        raise _datasets_failed(e)
    if example is None:
        raise HTTPException(status_code=422, detail=f"the first row of {split} does not fit the dataset's mapping")
    if "text" in example:
        return {"text": example["text"], "templated": False}
    if "tokens" in example:
        # A sentence of words for a tagging run: a line per word with its labels, as the encoder's heads learn them
        parts = [p for p in ("tokens", "upos", "xpos", "feats", "lemma", "head", "deprel") if p in example]
        lines = ["\t".join(parts)] + ["\t".join(str(example[p][i]) for p in parts)
                                       for i in range(len(example["tokens"]))]
        return {"text": "\n".join(lines), "templated": False}
    try:
        chat = chat_template.template_of(await mlflow.model_file(model, "tokenizer_config.json"),
                                         await mlflow.model_file(model, "chat_template.jinja"))
        return {"text": chat_template.render(chat, example["messages"]), "templated": True}
    except mlflow.MlflowError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except chat_template.TemplateMissing as e:
        raise HTTPException(status_code=422, detail=str(e))
    except TemplateError as e:
        raise HTTPException(status_code=422, detail=f"the model's chat template cannot format this example: {e}")


# --- Runs: Meep² training jobs in a queue per node --------------------------

DECISIONS = (f"decisions of Meep²'s plan, by name, each the person's: of the recipe {list(runs.RECIPE_FIELDS)}, "
             f"of the overrides {list(runs.OVERRIDE_FIELDS)}, or of the job {list(runs.JOB_FIELDS)}; Meep²'s auto "
             "mode decides every one not given")

class Milestones(BaseModel):
    """Meep²'s milestones: the adapter kept apart at a share of the training and, with an evaluation set, the
    model's answers to it scored by the scoring service."""

    every: float = Field(..., gt=0, le=1, description="the share of the planned steps between milestones, such as "
                                                       "0.02 for every 2%; there is one at the last step too. With "
                                                       "growth, the share before the first milestone")
    growth: Optional[float] = Field(None, gt=1, description="milestones at growing distances: each distance between two "
                                                            "is growth times the one before (1.5 with a first distance "
                                                            "of 500: steps 500, 1250, 2375, ...), often at the start "
                                                            "and seldom later; equal distances when not given")
    eval_dataset_id: Optional[str] = Field(None, description="the evaluation set: a dataset of Datasets whose mapping "
                                                             "gives each row's prompt and its expected answer; "
                                                             "without it a milestone keeps the adapter only")
    eval_dataset_version: Optional[int] = Field(None, ge=1, description="its version; its latest ready one when "
                                                                        "not given")
    eval_split: str = Field("train", description="the split of the evaluation set")
    group_column: Optional[str] = Field(None, description="a column whose value groups the rows, each group scored "
                                                          "apart, such as the translation direction")
    source_column: Optional[str] = Field(None, description="a column holding each row's source alone, for the "
                                                           "answer's length cap (2 x its tokens + 32); the prompt's "
                                                           "last user message when not given")
    metrics: List[str] = Field([], description="the scoring service's metrics computed on each group's answers, "
                                               "such as ['chrf', 'bleu']; required with an evaluation set")
    weights: Optional[Literal["lora", "qlora", "fp8", "nvfp4"]] = Field(
        None, description="a choice run's: the method whose weights answer the evaluation set when it is not the "
                          "training's, such as qlora for the NF4 base a 24 GB GPU serves; Meep² loads a second copy "
                          "of the base so and copies the adapter and the head into it at each milestone")


async def _milestones(token: str, wanted: Optional[Milestones], task: str = "sft") -> Optional[Dict[str, Any]]:
    """The run's milestones as Forge keeps them, the evaluation set read from Datasets; task is the run's Meep²
    task, which decides the kind of evaluation set it takes."""
    if wanted is None:
        return None
    training, columns = None, []
    if wanted.eval_dataset_id is not None:
        try:
            training = await datasets.training(token, wanted.eval_dataset_id, wanted.eval_dataset_version)
            columns = [c["name"] for c in
                       (await datasets.version(token, wanted.eval_dataset_id, training["version"]))["columns"]]
        except datasets.DatasetsError as e:
            raise _datasets_failed(e)
    elif wanted.group_column or wanted.source_column or wanted.metrics or wanted.eval_dataset_version:
        raise HTTPException(status_code=422, detail="milestones: group_column, source_column, metrics and "
                                                    "eval_dataset_version are settings of an evaluation set; give "
                                                    "eval_dataset_id")
    try:
        return runs.milestones_of(wanted.every, training, columns, wanted.eval_split, wanted.group_column,
                                  wanted.source_column, wanted.metrics, task, wanted.weights, wanted.growth)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


class NewRun(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: str = Field(..., min_length=1, max_length=120)
    tags: Dict[str, str] = Field(default_factory=dict, description="names and values that link the run with what it "
                                                                   "is for, such as an experiment or a claim")
    dataset_id: str
    # The version of the dataset the run trains on; its latest ready version when not given
    dataset_version: Optional[int] = Field(None, ge=1)
    train_split: str = "train"
    # A split of the dataset to evaluate on, or a share of the training split held out, or neither
    eval_split: Optional[str] = None
    eval_holdout: float = Field(0, ge=0, le=runs.MAX_HOLDOUT)
    eval_dataset_id: Optional[str] = Field(None, description="a choice run's: a choice set apart from its dataset to "
                                                             "compute the evaluation loss on, every eval_every steps; "
                                                             "eval_split is then its split, train when not given")
    eval_dataset_version: Optional[int] = Field(None, ge=1, description="its version; its latest ready one when not "
                                                                        "given")
    eval_group_column: Optional[str] = Field(None, description="a column of that set whose value groups its rows: "
                                                               "the loss of each group is logged apart, as "
                                                               "eval_loss/<group>")
    base_model: str
    # lora, qlora, fp8 or nvfp4 for an SFT or choice run; bottleneck or lora for a tagging run
    method: Literal["lora", "qlora", "fp8", "nvfp4", "bottleneck"] = "lora"
    node: str
    register_model: bool = Field(True, alias="register")
    steps: Optional[int] = Field(None, gt=0, le=10_000_000)
    epochs: Optional[float] = Field(None, gt=0, le=100)
    # Decisions of Meep²'s plan the person sets, by name: fields of Meep²'s Recipe or Overrides
    decisions: Dict[str, Any] = Field({}, description=DECISIONS)
    milestones: Optional[Milestones] = None
    start_from: Optional[str] = Field(None, description="a choice run's: the state its training goes on from, "
                                                        "below the notebooks' models folder (~/thinkube/models): a "
                                                        "checkpoint folder of another run on the same data, such "
                                                        "as forge/<run id>/output/checkpoint-1500, which moves a "
                                                        "training to another node, or a .pt file of a state saved "
                                                        "outside Meep², such as forge/starts/jev-3000.pt")
    when: Literal["now", "slots"] = "now"
    across_slots: bool = False
    # 1 (highest) to 5 (lowest); the priority of Forge runs on the Priorities page when not given
    priority: Optional[int] = Field(None, ge=1, le=5)
    # Put the run in its node's queue as soon as its plan is ready
    queue: bool = False
    # Advanced: the job's memory and CPU cores, the person's choice; Forge sizes the memory and the node's
    # default gives the CPU cores when they are not set
    memory_gb: Optional[int] = Field(None, ge=4, le=1024)
    cpu_cores: Optional[int] = Field(None, ge=1, le=256)


def _queue_connected(db: Session) -> None:
    if worker.credential(db) is None:
        raise HTTPException(status_code=409, detail="the training queue has no Control token; connect it on "
                                                    "Forge's Slots page first, so that it can start jobs for you")


async def _meepsquared_environment(token: str) -> None:
    try:
        found = next((v for v in await control.venvs(token) if v["name"] == runs.MEEPSQUARED_KERNEL), None)
    except control.ControlError as e:
        raise _control_failed(e)
    if found is None or found.get("status") != "success":
        state = "is not built" if found else "does not exist"
        raise HTTPException(status_code=422, detail=f"the Python environment {runs.MEEPSQUARED_KERNEL} {state}; create it in "
                                                    "Thinkube Control (Jupyter environments) with the package meepsquared")


def _run_dict(run: Run) -> Dict[str, Any]:
    """The run, with its time left and the memory its training job asks for: the person's, or Meep²'s
    plan's; null, with Meep²'s reason, while the plan does not size it."""
    memory = run.memory_gb if run.memory_gb is not None else (runs.train_memory_gb(run) if runs.sized(run) else None)
    return {**run.to_dict(), "eta_seconds": runs.eta_seconds(run), "training_memory_gb": memory,
            "memory_reason": runs.memory_reason(run.plan) if run.plan else None}


@router.post("/runs", operation_id="forge_create_run")
async def create_run(new: NewRun, user: User = Depends(get_current_user), token: str = Depends(oauth2_scheme),
                     db: Session = Depends(get_db)):
    """A new run: Forge builds its Meep² job, and the queue worker asks Meep² for its plan on the node."""
    _queue_connected(db)
    eval_set = None
    if new.eval_dataset_id is not None:
        try:
            other = await datasets.training(token, new.eval_dataset_id, new.eval_dataset_version)
            columns = [c["name"] for c in (await datasets.version(token, new.eval_dataset_id, other["version"]))["columns"]]
        except datasets.DatasetsError as e:
            raise _datasets_failed(e)
        try:
            eval_set = runs.evaluation_set(other, columns, new.eval_split or "train", new.eval_group_column)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
    elif new.eval_group_column is not None or new.eval_dataset_version is not None:
        raise HTTPException(status_code=422, detail="eval_group_column and eval_dataset_version are settings of an "
                                                    "evaluation set apart from the run's dataset; give eval_dataset_id")
    try:
        evaluation = runs.evaluation_of(None if eval_set else new.eval_split, new.eval_holdout, eval_set)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    try:
        dataset = runs.dataset_for_run(await datasets.training(token, new.dataset_id, new.dataset_version),
                                       new.train_split, evaluation)
    except datasets.DatasetsError as e:
        raise _datasets_failed(e)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    # A choice dataset trains Meep²'s task choice: a model that scores candidates, which the LLM Gateway cannot serve.
    # A dataset of words trains Meep²'s task tagging: a tagger and a parser, which the heads backend serves
    task = runs.task_of(dataset["format"])
    if task == "choice" and new.register_model:
        raise HTTPException(status_code=422, detail=f"{dataset['name']} is a choice dataset: its model scores "
                                                    "candidates and is not registered for the LLM Gateway; set "
                                                    "register to false")
    if task == "tagging" and new.register_model:
        raise HTTPException(status_code=422, detail=f"{dataset['name']} is a dataset of words: its tagger is not "
                                                    "registered as a language model for the LLM Gateway; set "
                                                    "register to false")
    milestones = await _milestones(token, new.milestones, task)
    try:
        job = runs.meepsquared_job(new.method, new.steps, new.epochs, new.decisions, evaluation, milestones, task,
                                   new.start_from)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    if new.when == "now" and new.across_slots:
        raise HTTPException(status_code=422, detail="across_slots is for a run that waits for slots")
    await _meepsquared_environment(token)
    base = next((m for m in await _catalog(token) if m["id"] == new.base_model), None)
    if base is None or not trainable(base, task):
        kind = ("a mirrored encoder (task fill-mask) of the catalogue, which a tagging run trains" if task == "tagging"
                else "a mirrored BF16 text model of the catalogue")
        raise HTTPException(status_code=422, detail=f"{new.base_model} is not {kind}")
    model = None
    if new.register_model:
        try:
            model = runs.model_id(new.name)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
        # A run that failed or was cancelled registered nothing; its name can be used again
        taken = db.query(Run).filter(Run.model_id == model, Run.status.notin_(runs.UNSUCCESSFUL)).first()
        if taken or any(m["id"] == model for m in await _catalog(token)):
            raise HTTPException(status_code=409, detail=f"the model {model} exists already; give the run another name")
    run = Run(id=str(uuid.uuid4()), name=new.name, dataset_id=new.dataset_id, dataset_version=dataset["version"],
              dataset=dataset, evaluation=evaluation, milestones=milestones,
              base_model=new.base_model,
              method=new.method, node=new.node, register=new.register_model, model_id=model, job=job,
              when=new.when, across_slots=new.across_slots, queue_on_plan=new.queue, memory_gb=new.memory_gb,
              priority=new.priority if new.priority is not None else await scheduled.priority("forge_run"),
              cpu_cores=new.cpu_cores, status="preprocessing", created_by=user.preferred_username,
              tags=_checked_tags(new.tags) or None)
    try:
        run.mlflow_experiment_id, run.mlflow_run_id = await runfiles.create(run.name, run.id, dataset)
    except runfiles.RunFilesError as e:
        raise HTTPException(status_code=502, detail=str(e))
    db.add(run)
    db.commit()
    db.refresh(run)
    return _run_dict(run)


def _task_only_fields(run: Run, what: str) -> None:
    if run.kind == "task":
        raise HTTPException(status_code=409, detail=f"run {run.name} is a task of Mill, which {what}")


def _run(db: Session, run_id: str) -> Run:
    run = db.query(Run).filter(Run.id == run_id).first()
    if run is None:
        raise HTTPException(status_code=404, detail=f"run {run_id} not found")
    return run


async def _refresh_export(db: Session, run: Run, token: str) -> None:
    """The exports' job states, read again from Control while they are open. A failed NVFP4 export
    keeps what its cell raised, such as Control's refusal to publish it."""
    for field in ("export", "nvfp4"):
        exported = getattr(run, field)
        if not exported or exported["status"] in runs.JOB_FINAL:
            continue
        try:
            job = await control.job(token, exported["job_id"])
        except control.ControlError as e:
            raise _control_failed(e)
        error = worker.raised(job) if job["status"] == "error" else job.get("error")
        setattr(run, field, {**exported, "status": job["status"], "error": error})
    db.commit()
    db.refresh(run)


TAG_NAME = re.compile(r"^[a-z][a-z0-9_.-]{0,39}$")
TAG_VALUE_LENGTH = 200


def _checked_tags(tags: Dict[str, str]) -> Dict[str, str]:
    for name, value in tags.items():
        if not TAG_NAME.match(name):
            raise HTTPException(status_code=422, detail="a tag's name is lowercase letters, digits, dots, hyphens and "
                                                        f"underscores, at most 40: {name!r}")
        if len(value) > TAG_VALUE_LENGTH:
            raise HTTPException(status_code=422, detail=f"the value of the tag {name} is at most {TAG_VALUE_LENGTH} "
                                                        "characters")
    return tags


class RunTags(BaseModel):
    tags: Dict[str, str] = Field(..., description="the tags to attach, by name; a tag given with an empty value is "
                                                  "removed, the run's other tags stay")


@router.get("/runs", operation_id="forge_list_runs")
async def list_runs(tag: List[str] = Query(default_factory=list, description="only the runs with this tag, written "
                                           "name=value; given several times, a run has them all"),
                    user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Every run, newest first, as the queue worker last recorded it, each with its tags. With tag, only the runs
    that carry it: this is how the runs of one experiment are found."""
    wanted = {}
    for item in tag:
        name, found, value = item.partition("=")
        if not found or not name:
            raise HTTPException(status_code=422, detail=f"a tag is written name=value: {item!r}")
        wanted[name] = value
    return [_run_dict(r) for r in db.query(Run).order_by(Run.created_at.desc()).all()
            if all((r.tags or {}).get(name) == value for name, value in wanted.items())]


@router.put("/runs/{run_id}/tags", operation_id="forge_tag_run")
async def tag_run(run_id: str, body: RunTags, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Attach tags to a run, a fine-tune or a task: names and values that link it with what it is for, such as
    experiment, claim or setup. A tag given with an empty value is removed. forge_list_runs finds runs by tag."""
    run = _run(db, run_id)
    merged = {**(run.tags or {}), **_checked_tags(body.tags)}
    run.tags = {name: value for name, value in merged.items() if value != ""} or None
    db.commit()
    db.refresh(run)
    return _run_dict(run)


@router.get("/runs/{run_id}", operation_id="forge_get_run")
async def get_run(run_id: str, user: User = Depends(get_current_user), token: str = Depends(oauth2_scheme),
                  db: Session = Depends(get_db)):
    """The run, with its job at the Scheduler now: the preprocessing job while its data is preprocessed, the plan
    job while it plans, else its training's. A job made before Forge's jobs went to the Scheduler is not there,
    and the answer says so."""
    run = _run(db, run_id)
    if run.kind == "task":
        return {**_run_dict(run), "job": None}
    await _refresh_export(db, run, token)
    await _refresh_scorings(db, run, token)
    job_id = ((run.preprocess or {}).get("job_id") if run.status == "preprocessing"
              else run.plan_job_id if run.status in ("planning", "revising") else run.job_id)
    job = None
    if job_id:
        try:
            job = await control.job(token, job_id)
        except control.ControlError as e:
            if e.status != 404:
                raise _control_failed(e)
            job = {"job_id": job_id, "status": "unknown",
                   "error": "not a job of the Scheduler: it was a notebook job of Thinkube Control, made before "
                            "Forge's jobs went to the Scheduler"}
    return {**_run_dict(run), "job": job}


@router.get("/runs/{run_id}/progress", operation_id="forge_run_progress")
async def run_progress(run_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """The run's metrics from MLflow; null while the training has not begun. A task run reports to Mill, not
    MLflow: its answer is its run of Mill (mill_run, null before its first start) and that run's page."""
    run = _run(db, run_id)
    if run.kind == "task":
        mill_run = (run.task or {}).get("mill_run")
        return {"kind": "task", "mill_run": mill_run,
                "url": f"https://control.{settings.DOMAIN_NAME}/x/mill/runs/{mill_run}" if mill_run else None}
    try:
        found = await mlflow.progress(run.id)
    except mlflow.MlflowError as e:
        raise HTTPException(status_code=502, detail=str(e))
    if found and run.mlflow_run_id != found["mlflow_run_id"]:
        run.mlflow_run_id = found["mlflow_run_id"]
        db.commit()
    return found


class ReferenceRequest(BaseModel):
    reference_run_id: Optional[str] = Field(None, description="the run to compare this run's training loss with; "
                                                              "null removes the reference")


def _not_comparable(run: Run, other: Run) -> None:
    """Refuses a pair whose losses at one step are not comparable, naming each difference."""
    found = reference.differences(run, other)
    if found:
        raise HTTPException(status_code=409, detail=(
            f"{reference.label(run)} and {reference.label(other)} do not read the same samples at each step, so "
            "their losses are not "
            f"compared step by step: {'; '.join(found)}"))


@router.put("/runs/{run_id}/reference", operation_id="forge_set_reference")
async def set_reference(run_id: str, request: ReferenceRequest, user: User = Depends(get_current_user),
                        db: Session = Depends(get_db)):
    """Choose the reference run of a run: the run its training loss is compared with, step by step
    (forge_compare_with_reference). Refused unless both runs read the same samples at each step: the same task,
    samples (or subwords) per update, training rows, epochs or steps asked for, and planned steps; the refusal
    names each difference. Null removes the reference."""
    run = _run(db, run_id)
    if request.reference_run_id is not None:
        if request.reference_run_id == run.id:
            raise HTTPException(status_code=422, detail="a run is not its own reference")
        _not_comparable(run, _run(db, request.reference_run_id))
    run.reference_run_id = request.reference_run_id
    db.commit()
    db.refresh(run)
    return _run_dict(run)


@router.get("/runs/{run_id}/reference", operation_id="forge_compare_with_reference")
async def compare_with_reference(run_id: str, window: int = Query(reference.WINDOW, ge=1, le=100000),
                                 user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """The run's training loss beside its reference run's, on the steps both logged: each one's mean over windows
    of `window` steps and their difference (this run less the reference, negative where this run is lower), the
    mean difference, and the share of the common steps where this run's loss is lower, higher or equal. The pair is
    checked again, as forge_set_reference checks it, since a plan made again can change what a step reads.

    evaluation: when both runs evaluate on the same set apart from their datasets (the same set, version, split and
    group column), the evaluation loss and each group's (eval_loss/<group>) at the steps both evaluated, each with
    the reference's value and the difference; otherwise its differences name why not, and nothing is compared."""
    run = _run(db, run_id)
    if run.reference_run_id is None:
        raise HTTPException(status_code=404, detail=f"run {run.name} has no reference run; choose one with "
                                                    "forge_set_reference")
    other = _run(db, run.reference_run_id)
    _not_comparable(run, other)
    try:
        mine = await mlflow.metric(run.id, "loss")
        theirs = await mlflow.metric(other.id, "loss")
    except mlflow.MlflowError as e:
        raise HTTPException(status_code=502, detail=str(e))
    # The evaluation losses, overall and by group, at the steps both evaluated, when both evaluate on one set
    differences = reference.evaluation_differences(run, other)
    evaluation: Dict[str, Any] = {"differences": differences, "loss": [], "groups": {}}
    if not differences:
        try:
            mine_eval = await mlflow.metrics_named(run.id, "eval_loss") or {}
            theirs_eval = await mlflow.metrics_named(other.id, "eval_loss") or {}
        except mlflow.MlflowError as e:
            raise HTTPException(status_code=502, detail=str(e))
        evaluation["loss"] = reference.at_common_steps(mine_eval.get("eval_loss", []), theirs_eval.get("eval_loss", []))
        prefix = mlflow.EVAL_GROUP_LOSS_PREFIX
        evaluation["groups"] = {name[len(prefix):]: reference.at_common_steps(mine_eval[name], theirs_eval[name])
                                for name in sorted(set(mine_eval) & set(theirs_eval)) if name.startswith(prefix)}
    return {"reference": {"id": other.id, "name": other.name, "status": other.status},
            **reference.compare(mine or [], theirs or [], window), "evaluation": evaluation}


class Replan(BaseModel):
    decisions: Dict[str, Any] = Field({}, description=DECISIONS)
    milestones: Optional[Milestones] = Field(None, description="the run's milestones, replacing its earlier ones; "
                                                               "null removes them; the earlier ones stay when not "
                                                               "given")
    measure: bool = Field(False, description="measure again on the GPU: plan without reusing the last plan's "
                                             "measurements, which Meep² otherwise reuses for any change they do "
                                             "not depend on")


@router.post("/runs/{run_id}/plan", operation_id="forge_plan_again")
async def replan(run_id: str, request: Replan, user: User = Depends(get_current_user),
                 token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):
    """Plan the run again with the decisions given, which replace the run's earlier ones; Meep² reports each one
    as the person's. The data is preprocessed again first (found at once when nothing that made it changed).
    The new plan is in the run once its status is planned again.

    The new plan reuses the measurements of the run's last plan when nothing they depend on changed (Meep² says;
    for a choice run: the model, the method, the attention, the LoRA rank and targets, the head, the candidates per
    pass, and data no longer than the longest question measured): status revising, a job on a CPU that loads no
    model, and the plan's line "measurements" names the plan it reused. Otherwise, or with measure: true, it plans
    on the GPU, measuring, and that line says why."""
    run = _run(db, run_id)
    _task_only_fields(run, "has no plan")
    if run.job_id is not None or run.status not in ("planned", "queued", "failed"):
        raise HTTPException(status_code=409, detail=f"run {run.name} is {run.status}; only a run that has not trained "
                                                    "is planned again")
    task = run.job.get("task", "sft")
    milestones = await _milestones(token, request.milestones, task) if "milestones" in request.model_fields_set \
        else run.milestones
    try:
        job = runs.meepsquared_job(run.method, run.job.get("steps"), run.job.get("epochs"), request.decisions,
                                   run.evaluation, milestones, task, run.job.get("start_from"))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    run.reuse = None if request.measure else runs.reuse_of(run, run.plan, run.plan_job_id, run.name, run.node)
    run.measure = request.measure
    run.job, run.milestones = job, milestones
    run.queue_on_plan = run.status == "queued"
    run.status, run.plan, run.plan_job_id, run.revises, run.preprocess, run.position, run.error, \
        run.finished_at = "preprocessing", None, None, None, None, None, None, None
    db.commit()
    db.refresh(run)
    return _run_dict(run)


class QueueRequest(BaseModel):
    when: Optional[Literal["now", "slots"]] = None
    across_slots: Optional[bool] = None
    priority: Optional[int] = Field(None, ge=1, le=5)


@router.post("/runs/{run_id}/queue", operation_id="forge_queue_run")
async def queue_run(run_id: str, request: QueueRequest, user: User = Depends(get_current_user),
                    db: Session = Depends(get_db)):
    """Put a planned run at the end of its node's queue, or change when a waiting run may start and its priority."""
    run = _run(db, run_id)
    if request.priority is not None:
        if run.status not in runs.BEFORE_PLAN + ("planned",) + runs.WAITING:
            raise HTTPException(status_code=409, detail=f"run {run.name} is {run.status}; its priority is changed "
                                                        "while it waits, queued or paused")
        run.priority = request.priority
    if request.when is not None:
        run.when = request.when
    if request.across_slots is not None:
        run.across_slots = request.across_slots
    if run.when == "now" and run.across_slots:
        raise HTTPException(status_code=422, detail="across_slots is for a run that waits for slots")
    if run.kind == "task" and run.when == "slots":
        raise HTTPException(status_code=422, detail=f"run {run.name} is a task of Mill, which runs now: a slot "
                                                    "needs a run's time left, and a task does not know it")
    if run.status == "planned":
        if not runs.sized(run):
            raise HTTPException(status_code=409, detail=f"run {run.name} cannot be queued: Meep²'s plan does not size "
                                                        f"its training job ({runs.memory_reason(run.plan)}); set its "
                                                        "memory under Advanced")
        worker.enqueue(db, run)
    elif run.status in runs.BEFORE_PLAN:
        run.queue_on_plan = True
    elif run.status not in runs.WAITING:
        raise HTTPException(status_code=409, detail=f"run {run.name} is {run.status}; it cannot be queued")
    db.commit()
    db.refresh(run)
    return _run_dict(run)


class PriorityRequest(BaseModel):
    priority: int = Field(..., ge=1, le=5)


@router.post("/runs/{run_id}/priority", operation_id="forge_set_run_priority")
async def set_run_priority(run_id: str, request: PriorityRequest, user: User = Depends(get_current_user),
                           db: Session = Depends(get_db)):
    """A waiting run's priority, 1 (highest) to 5 (lowest); the worker decides with it at its next tick."""
    run = _run(db, run_id)
    if run.status not in runs.BEFORE_PLAN + ("planned",) + runs.WAITING:
        raise HTTPException(status_code=409, detail=f"run {run.name} is {run.status}; its priority is changed "
                                                    "while it waits, queued or paused")
    run.priority = request.priority
    db.commit()
    db.refresh(run)
    return _run_dict(run)


class ResourcesRequest(BaseModel):
    # Advanced: the person's memory and CPU cores for the run's jobs; null gives them back to auto mode
    memory_gb: Optional[int] = Field(None, ge=4, le=1024)
    cpu_cores: Optional[int] = Field(None, ge=1, le=256)


@router.post("/runs/{run_id}/resources", operation_id="forge_set_run_resources")
async def set_run_resources(run_id: str, request: ResourcesRequest, user: User = Depends(get_current_user),
                            db: Session = Depends(get_db)):
    """A waiting run's memory and CPU cores, the person's choice; its next job asks for them."""
    run = _run(db, run_id)
    if run.status not in runs.BEFORE_PLAN + ("planned",) + runs.WAITING:
        raise HTTPException(status_code=409, detail=f"run {run.name} is {run.status}; its memory and cores are "
                                                    "changed while it waits, queued or paused")
    if run.kind == "task" and (request.memory_gb is None or request.cpu_cores is None):
        raise HTTPException(status_code=422, detail=f"run {run.name} is a task of Mill, whose pod is given its "
                                                    "memory and cores: give both")
    run.memory_gb, run.cpu_cores = request.memory_gb, request.cpu_cores
    db.commit()
    db.refresh(run)
    return _run_dict(run)


@router.post("/runs/{run_id}/pause", operation_id="forge_pause_run")
async def pause_run(run_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Hold a waiting run until it is resumed; a running one stops at its next step and keeps its checkpoint."""
    run = _run(db, run_id)
    if run.status in ("queued", "paused"):
        run.status, run.paused_by = "paused", "user"
    elif run.status == "running":
        try:
            await runfiles.RunFiles().request_stop(run)
        except runfiles.RunFilesError as e:
            raise HTTPException(status_code=502, detail=str(e))
        run.status, run.paused_by, run.stop_requested_at = "stopping", "user", worker.utcnow()
    elif run.status == "stopping":
        run.paused_by = "user"
    else:
        raise HTTPException(status_code=409, detail=f"run {run.name} is {run.status}; it cannot be paused")
    db.commit()
    db.refresh(run)
    return _run_dict(run)


@router.post("/runs/{run_id}/resume", operation_id="forge_resume_run")
async def resume_run(run_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """A paused run, or a failed one, back to its node's queue; it goes on from its newest checkpoint."""
    run = _run(db, run_id)
    if run.kind == "task":
        raise HTTPException(status_code=409, detail=f"run {run.name} is a task of Mill, which Mill runs on a node "
                                                    "itself now: give it to Mill with mill_run_on_node")
    if run.status == "paused":
        run.status, run.paused_by, run.preempted_by = "queued", None, None
    elif run.status == "failed" and run.plan is not None:
        worker.enqueue(db, run)
        run.error, run.finished_at = None, None
    else:
        raise HTTPException(status_code=409, detail=f"run {run.name} is {run.status}; only a paused or failed run is resumed")
    db.commit()
    db.refresh(run)
    return _run_dict(run)


@router.post("/runs/{run_id}/cancel", operation_id="forge_cancel_run")
async def cancel_run(run_id: str, user: User = Depends(get_current_user), token: str = Depends(oauth2_scheme),
                     db: Session = Depends(get_db)):
    """End a run that has not ended: its job, when one holds the node, is cancelled at Control."""
    run = _run(db, run_id)
    if run.status in runs.ENDED:
        return _run_dict(run)
    open_job = (run.job_id if run.status in runs.TRAINING
                else run.plan_job_id if run.status in ("planning", "revising")
                else (run.preprocess or {}).get("job_id") if run.status == "preprocessing" else None)
    if open_job:
        try:
            await control.cancel_job(token, open_job)
        except control.ControlError as e:
            raise _control_failed(e)
    run.status, run.position, run.finished_at, run.stop_requested_at = "cancelled", None, worker.utcnow(), None
    run.waiting = None
    db.commit()
    db.refresh(run)
    return _run_dict(run)


class Order(BaseModel):
    runs: List[str]


@router.put("/queue/{node}/order", operation_id="forge_order_queue")
async def reorder(node: str, order: Order, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """The order of a node's waiting runs: every queued and paused run of the node, first to last."""
    waiting = db.query(Run).filter(Run.node == node, Run.status.in_(runs.WAITING)).all()
    if sorted(order.runs) != sorted(r.id for r in waiting):
        raise HTTPException(status_code=422, detail=f"the order must name each waiting run of {node} once: "
                                                    f"{sorted(r.id for r in waiting)}")
    by_id = {r.id: r for r in waiting}
    for position, run_id in enumerate(order.runs, start=1):
        by_id[run_id].position = position
    db.commit()
    return [_run_dict(by_id[i]) for i in order.runs]


@router.get("/queue", operation_id="forge_queue")
async def queue(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Each node of the queue: its runs in order, its slot now and its next one, and the worker's note."""
    now = worker.utcnow()
    by_node: Dict[str, List[Slot]] = {}
    for s in db.query(Slot).all():
        by_node.setdefault(s.node, []).append(s)
    active = db.query(Run).filter(Run.status.in_(runs.BEFORE_PLAN + ("planned",) + runs.WAITING
                                                 + runs.TRAINING)).all()
    nodes = sorted(set(by_node) | {r.node for r in active})
    found = []
    for node in nodes:
        window = slots.active(by_node.get(node, []), now)
        upcoming = slots.upcoming(by_node.get(node, []), now)
        mine = sorted((r for r in active if r.node == node),
                      key=lambda r: (r.status not in runs.TRAINING, r.position is None, r.position or 0, r.created_at))
        found.append({"node": node, "slot": window.to_dict() if window else None,
                      "next_slot": upcoming.to_dict() if upcoming else None,
                      "runs": [_run_dict(r) for r in mine]})
    return {"nodes": found, "worker": {**worker.state, "connected": worker.credential(db) is not None}}


# --- Slots -------------------------------------------------------------------

class SlotRequest(BaseModel):
    node: str = Field(..., min_length=1)
    days: List[int] = Field(..., description="the days of the week it opens, 0 (Monday) to 6 (Sunday)")
    start: str = Field(..., description="the time it opens, HH:MM")
    end: str = Field(..., description="the time it closes, HH:MM; before start, it closes the next day")
    timezone: str = Field(slots.DEFAULT_TIMEZONE, description="an IANA time zone")


def _slot_dict(db: Session, slot: Slot) -> Dict[str, Any]:
    """A slot with its node's next window."""
    now = worker.utcnow()
    mine = db.query(Slot).filter(Slot.node == slot.node).all()
    upcoming = slots.active(mine, now) or slots.upcoming(mine, now)
    return {**slot.to_dict(), "next_window": upcoming.to_dict() if upcoming else None}


def _checked(request: SlotRequest) -> None:
    try:
        slots.check(request.days, request.start, request.end, request.timezone)
    except slots.SlotError as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.get("/slots", operation_id="forge_list_slots")
async def list_slots(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Every slot: the weekly windows in which a run that waits for slots may train on its node."""
    return [_slot_dict(db, s) for s in db.query(Slot).order_by(Slot.node, Slot.start).all()]


@router.post("/slots", operation_id="forge_create_slot")
async def create_slot(request: SlotRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """A new weekly window of a node, in which its runs that wait for slots may train."""
    _checked(request)
    slot = Slot(id=str(uuid.uuid4()), node=request.node, days=sorted(request.days), start=request.start,
                end=request.end, timezone=request.timezone, created_by=user.preferred_username)
    db.add(slot)
    db.commit()
    db.refresh(slot)
    return _slot_dict(db, slot)


def _slot(db: Session, slot_id: str) -> Slot:
    slot = db.get(Slot, slot_id)
    if slot is None:
        raise HTTPException(status_code=404, detail=f"slot {slot_id} not found")
    return slot


@router.put("/slots/{slot_id}", operation_id="forge_update_slot")
async def update_slot(slot_id: str, request: SlotRequest, user: User = Depends(get_current_user),
                      db: Session = Depends(get_db)):
    """A slot changed: its node, days, times and time zone."""
    _checked(request)
    slot = _slot(db, slot_id)
    slot.node, slot.days, slot.start, slot.end, slot.timezone = \
        request.node, sorted(request.days), request.start, request.end, request.timezone
    db.commit()
    db.refresh(slot)
    return _slot_dict(db, slot)


@router.delete("/slots/{slot_id}", operation_id="forge_delete_slot")
async def delete_slot(slot_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Remove a slot. A window that is open ends with it: the worker pauses its runs at the next tick."""
    db.delete(_slot(db, slot_id))
    db.commit()
    return {"deleted": slot_id}


# --- The priority of a new run ----------------------------------------------

@router.get("/run-priority")
async def run_priority(user: User = Depends(get_current_user)):
    """The priority a run given none gets: the Scheduler's priority of Forge runs, which a person sets on the
    Scheduler's Priorities page."""
    try:
        return {"priority": await scheduled.priority("forge_run")}
    except control.ControlError as e:
        raise _control_failed(e)


# --- The queue worker's token for Thinkube Control ---------------------------

@router.get("/worker", operation_id="forge_worker_status")
async def worker_status(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """The queue worker: whether it holds a Control token to start jobs with, whose, and its last tick."""
    found = worker.credential(db)
    return {**worker.state, "connected": found is not None, "username": found.username if found else None,
            "connected_at": found.created_at.isoformat() if found else None}


@router.post("/worker/connect")
async def connect_worker(user: User = Depends(get_current_user), token: str = Depends(oauth2_scheme),
                         db: Session = Depends(get_db)):
    """Give the queue worker a Control API token of the signed-in person, made by Control with their session.
    The worker gives the runs' jobs to the Scheduler with it, and their scripts call Control with that person's
    rights."""
    if worker.credential(db) is not None:
        raise HTTPException(status_code=409, detail="the queue is connected already; disconnect it first")
    try:
        made = await control.create_api_token(token, "Forge training queue")
    except control.ControlError as e:
        raise _control_failed(e)
    db.add(WorkerCredential(id=worker.CREDENTIAL_ID, token=made["token"], token_id=made["id"],
                            username=user.preferred_username))
    db.commit()
    return await worker_status(user, db)


@router.delete("/worker/connect")
async def disconnect_worker(user: User = Depends(get_current_user), token: str = Depends(oauth2_scheme),
                            db: Session = Depends(get_db)):
    """Revoke the worker's Control token; the queue stops starting jobs until it is connected again."""
    found = worker.credential(db)
    if found is None:
        raise HTTPException(status_code=409, detail="the queue is not connected")
    try:
        await control.revoke_api_token(token, found.token_id)
    except control.ControlError as e:
        raise _control_failed(e)
    db.delete(found)
    db.commit()
    return await worker_status(user, db)


def _model_of(run: Run) -> str:
    if not run.model_id:
        raise HTTPException(status_code=409, detail=f"run {run.name} does not register a model")
    return run.model_id


@router.get("/runs/{run_id}/model")
async def run_model(run_id: str, user: User = Depends(get_current_user), token: str = Depends(oauth2_scheme),
                    db: Session = Depends(get_db)):
    """The state of the run's model in the LLM Gateway."""
    try:
        return await control.model_status(token, _model_of(_run(db, run_id)))
    except control.ControlError as e:
        raise _control_failed(e)


class LoadRequest(BaseModel):
    node: Optional[str] = None


@router.post("/runs/{run_id}/model/load")
async def load_run_model(run_id: str, request: LoadRequest, user: User = Depends(get_current_user),
                         token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):
    try:
        return await control.load_model(token, _model_of(_run(db, run_id)), request.node)
    except control.ControlError as e:
        raise _control_failed(e)


@router.post("/runs/{run_id}/model/unload")
async def unload_run_model(run_id: str, user: User = Depends(get_current_user), token: str = Depends(oauth2_scheme),
                           db: Session = Depends(get_db)):
    try:
        return await control.unload_model(token, _model_of(_run(db, run_id)))
    except control.ControlError as e:
        raise _control_failed(e)


@router.get("/runs/{run_id}/base")
async def base_model(run_id: str, user: User = Depends(get_current_user), token: str = Depends(oauth2_scheme),
                     db: Session = Depends(get_db)):
    """The state of the run's base model in the LLM Gateway, to compare the two."""
    try:
        return await control.model_status(token, _run(db, run_id).base_model)
    except control.ControlError as e:
        raise _control_failed(e)


@router.post("/runs/{run_id}/base/load")
async def load_base_model(run_id: str, request: LoadRequest, user: User = Depends(get_current_user),
                          token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):
    try:
        return await control.load_model(token, _run(db, run_id).base_model, request.node)
    except control.ControlError as e:
        raise _control_failed(e)


@router.post("/runs/{run_id}/base/unload")
async def unload_base_model(run_id: str, user: User = Depends(get_current_user), token: str = Depends(oauth2_scheme),
                            db: Session = Depends(get_db)):
    try:
        return await control.unload_model(token, _run(db, run_id).base_model)
    except control.ControlError as e:
        raise _control_failed(e)


class Turn(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str = Field(..., max_length=100_000)


class Chat(BaseModel):
    target: Literal["base", "tuned", "gguf", "nvfp4"]
    messages: List[Turn] = Field(..., min_length=1, max_length=200)
    max_tokens: int = Field(512, ge=1, le=8192)
    temperature: float = Field(0.7, ge=0, le=2)


@router.post("/runs/{run_id}/chat")
async def chat(run_id: str, request: Chat, user: User = Depends(get_current_user), token: str = Depends(oauth2_scheme),
               db: Session = Depends(get_db)):
    """An answer of the fine-tuned model or of its base model, through the LLM Gateway."""
    run = _run(db, run_id)
    model = {"tuned": lambda: _model_of(run), "base": lambda: run.base_model, "gguf": lambda: _gguf_of(run),
             "nvfp4": lambda: _nvfp4_of(run)}[request.target]()
    try:
        return await gateway.chat(token, model, [t.model_dump() for t in request.messages],
                                  request.max_tokens, request.temperature)
    except gateway.GatewayError as e:
        raise HTTPException(status_code=e.status if 400 <= e.status < 500 else 502, detail=e.detail)


def _gguf_of(run: Run) -> str:
    if not run.export or run.export["status"] != "completed":
        raise HTTPException(status_code=409, detail=f"run {run.name} has no completed GGUF export")
    return run.export["model_id"]


class ExportRequest(BaseModel):
    quantization: Literal["Q8_0", "F16"] = "Q8_0"
    node: str


@router.post("/runs/{run_id}/export")
async def export_run(run_id: str, request: ExportRequest, user: User = Depends(get_current_user),
                     token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):
    """Convert the run's registered model to a GGUF file, served by llama.cpp: a job of the Scheduler on the node, without a GPU."""
    run = _run(db, run_id)
    if not (run.register and run.status == "completed"):
        raise HTTPException(status_code=409, detail=f"run {run.name} has no registered model to export")
    await _refresh_export(db, run, token)
    if run.export and run.export["status"] not in runs.UNSUCCESSFUL_JOB:
        raise HTTPException(status_code=409, detail=f"run {run.name} is exported already, or its export is running")
    base = next((m for m in await _catalog(token) if m["id"] == run.base_model), None)
    if base is None:
        raise HTTPException(status_code=409, detail=f"the base model {run.base_model} is no longer in the catalogue")
    try:
        job = await control.run_job(token, runs.export_request(run, base, request.quantization, request.node))
    except control.ControlError as e:
        raise _control_failed(e)
    run.export = {"model_id": f"{run.model_id}-gguf", "quantization": request.quantization, "node": request.node,
                  "job_id": job["job_id"], "status": job["status"], "error": job.get("error")}
    db.commit()
    db.refresh(run)
    return run.to_dict()


@router.get("/runs/{run_id}/gguf")
async def gguf_model(run_id: str, user: User = Depends(get_current_user), token: str = Depends(oauth2_scheme),
                     db: Session = Depends(get_db)):
    """The state of the run's GGUF model in the LLM Gateway."""
    try:
        return await control.model_status(token, _gguf_of(_run(db, run_id)))
    except control.ControlError as e:
        raise _control_failed(e)


@router.post("/runs/{run_id}/gguf/load")
async def load_gguf_model(run_id: str, request: LoadRequest, user: User = Depends(get_current_user),
                          token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):
    try:
        return await control.load_model(token, _gguf_of(_run(db, run_id)), request.node)
    except control.ControlError as e:
        raise _control_failed(e)


@router.post("/runs/{run_id}/gguf/unload")
async def unload_gguf_model(run_id: str, user: User = Depends(get_current_user), token: str = Depends(oauth2_scheme),
                            db: Session = Depends(get_db)):
    try:
        return await control.unload_model(token, _gguf_of(_run(db, run_id)))
    except control.ControlError as e:
        raise _control_failed(e)


# --- The NVFP4 export: served by vLLM on Blackwell GPUs --------------------

def _nvfp4_of(run: Run) -> str:
    if not run.nvfp4 or run.nvfp4["status"] != "completed":
        raise HTTPException(status_code=409, detail=f"run {run.name} has no completed NVFP4 export")
    return run.nvfp4["model_id"]


class Nvfp4Request(BaseModel):
    node: str
    calibration_rows: int = Field(runs.NVFP4_CALIBRATION_ROWS, ge=16, le=8192)


@router.post("/runs/{run_id}/export/nvfp4")
async def export_nvfp4(run_id: str, request: Nvfp4Request, user: User = Depends(get_current_user),
                       token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):
    """Quantize the run's registered model to NVFP4, calibrated on rows of the split it trained on, and
    publish it for vLLM: a job of the Scheduler with one GPU of a node that computes NVFP4."""
    run = _run(db, run_id)
    if not (run.register and run.status == "completed"):
        raise HTTPException(status_code=409, detail=f"run {run.name} has no registered model to export")
    await _refresh_export(db, run, token)
    if run.nvfp4 and run.nvfp4["status"] not in runs.UNSUCCESSFUL_JOB:
        raise HTTPException(status_code=409, detail=f"run {run.name} is exported to NVFP4 already, or its export is running")
    if not run.dataset:
        raise HTTPException(status_code=409, detail=f"run {run.name} records no dataset to calibrate on")
    try:
        status = await control.gpu_status(token)
    except control.ControlError as e:
        raise _control_failed(e)
    node = next((n for n in status["nodes"] if n["name"] == request.node), None)
    if node is None:
        raise HTTPException(status_code=422, detail=f"{request.node} is not a GPU node of the cluster")
    if not runs.nvfp4_capable(node.get("compute_capability")):
        raise HTTPException(status_code=422, detail=(
            f"{request.node} has a GPU of compute capability {node.get('compute_capability') or 'unknown'} "
            f"({node.get('gpu_product') or 'GPU'}); NVFP4 is computed by GPUs of compute capability "
            f"{runs.NVFP4_MIN_CAPABILITY[0]}.{runs.NVFP4_MIN_CAPABILITY[1]} or higher (Blackwell)"))
    busy = worker.Worker._forge_work(db, request.node)
    if busy:
        raise HTTPException(status_code=409, detail=f"{request.node} holds run {busy[0].name} on its GPU; export when "
                                                    "it is free")
    try:
        found = next((v for v in await control.venvs(token) if v["name"] == runs.NVFP4_KERNEL), None)
    except control.ControlError as e:
        raise _control_failed(e)
    if found is None or found.get("status") != "success":
        state = "is not built" if found else "does not exist"
        raise HTTPException(status_code=409, detail=(
            f"the NVFP4 export needs the Python environment {runs.NVFP4_KERNEL}, which {state}: create it in "
            f"Thinkube Control (Jupyter environments) with {', '.join(runs.NVFP4_PACKAGES)}"))
    base = next((m for m in await _catalog(token) if m["id"] == run.base_model), None)
    if base is None:
        raise HTTPException(status_code=409, detail=f"the base model {run.base_model} is no longer in the catalogue")
    try:
        job = await control.run_job(token, runs.nvfp4_request(run, base, request.node, request.calibration_rows))
    except control.ControlError as e:
        raise _control_failed(e)
    run.nvfp4 = {"model_id": f"{run.model_id}-nvfp4", "calibration_rows": request.calibration_rows,
                 "node": request.node, "job_id": job["job_id"], "status": job["status"], "error": job.get("error")}
    db.commit()
    db.refresh(run)
    return _run_dict(run)


# --- Scoring a finished choice run on a split of a dataset -------------------

class ScoreRequest(BaseModel):
    dataset_id: str = Field(description="a choice dataset of Datasets that maps the column right")
    dataset_version: Optional[int] = Field(None, description="its version; the latest ready one when not given")
    split: str = Field("test", description="the split whose questions are answered")
    group_column: Optional[str] = Field(None, description="a column whose value groups the rows, each group "
                                                          "counted apart")
    node: str = Field(description="the GPU node the scoring's job runs on")
    gpus: int = Field(1, ge=1, description="the GPUs of the node the scoring uses: one process on each, answering "
                                           "its share of the rows")


async def _refresh_scorings(db: Session, run: Run, token: str) -> None:
    """The scorings' job states, read again from Control while they are open; a completed one's counts, read from
    the run's files once."""
    if not run.scorings:
        return
    found = []
    for scoring in run.scorings:
        if scoring["status"] not in runs.JOB_FINAL:
            try:
                job = await control.job(token, scoring["job_id"])
            except control.ControlError as e:
                raise _control_failed(e)
            error = worker.raised(job) if job["status"] == "error" else job.get("error")
            scoring = {**scoring, "status": job["status"], "error": error}
        if scoring["status"] == "completed" and scoring.get("scores") is None:
            try:
                sent = await runfiles.RunFiles().scores(run, runs.scores_file(scoring["number"]))
            except runfiles.RunFilesError as e:
                raise HTTPException(status_code=502, detail=str(e))
            if sent is None:
                scoring = {**scoring, "status": "error", "error": f"the job completed and sent no "
                                                                  f"{runs.scores_file(scoring['number'])}"}
            else:
                scoring = {**scoring, "scores": sent["scores"], "answers": sent["answers"]}
        found.append(scoring)
    run.scorings = found
    db.commit()
    db.refresh(run)


@router.post("/runs/{run_id}/score", operation_id="forge_score_run")
async def score_run(run_id: str, request: ScoreRequest, user: User = Depends(get_current_user),
                    token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):
    """Answer each question of a split of a choice dataset with the choice model a completed choice run saved, and
    count the right answers by group: a job of the Scheduler with one GPU of the node. The run's scorings list it;
    once its job completes, its "scores" are {group: {"right", "of"}}, and each row's answer is in the run's
    folder, scores/<number>/answers.jsonl."""
    run = _run(db, run_id)
    if (run.job or {}).get("task") != "choice" or run.status != "completed":
        raise HTTPException(status_code=409, detail=f"run {run.name} is not a completed choice run")
    await _refresh_scorings(db, run, token)
    busy = worker.Worker._forge_work(db, request.node)
    if busy:
        raise HTTPException(status_code=409, detail=f"{request.node} holds run {busy[0].name} on its GPU; score when "
                                                    "it is free")
    try:
        training = await datasets.training(token, request.dataset_id, request.dataset_version)
        columns = [c["name"] for c in
                   (await datasets.version(token, request.dataset_id, training["version"]))["columns"]]
    except datasets.DatasetsError as e:
        raise _datasets_failed(e)
    try:
        scored = runs.scoring_set(training, columns, request.split, request.group_column)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    base = next((m for m in await _catalog(token) if m["id"] == run.base_model), None)
    if base is None:
        raise HTTPException(status_code=409, detail=f"the base model {run.base_model} is no longer in the catalogue")
    number = len(run.scorings or []) + 1
    try:
        job = await control.run_job(token, runs.score_request(run, base, scored, number, request.node,
                                                              request.gpus))
    except control.ControlError as e:
        raise _control_failed(e)
    run.scorings = [*(run.scorings or []), {
        "number": number, "dataset_id": scored["id"], "name": scored["name"], "version": scored["version"],
        "split": scored["split"], "group_column": scored["group_column"], "rows": scored["rows"],
        "node": request.node, "job_id": job["job_id"], "status": job["status"], "error": job.get("error"),
        "scores": None}]
    db.commit()
    db.refresh(run)
    return _run_dict(run)


@router.get("/runs/{run_id}/nvfp4")
async def nvfp4_model(run_id: str, user: User = Depends(get_current_user), token: str = Depends(oauth2_scheme),
                      db: Session = Depends(get_db)):
    """The state of the run's NVFP4 model in the LLM Gateway."""
    try:
        return await control.model_status(token, _nvfp4_of(_run(db, run_id)))
    except control.ControlError as e:
        raise _control_failed(e)


@router.post("/runs/{run_id}/nvfp4/load")
async def load_nvfp4_model(run_id: str, request: LoadRequest, user: User = Depends(get_current_user),
                           token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):
    """Load the NVFP4 model; the gateway places it only on GPUs that compute NVFP4."""
    try:
        return await control.load_model(token, _nvfp4_of(_run(db, run_id)), request.node)
    except control.ControlError as e:
        raise _control_failed(e)


@router.post("/runs/{run_id}/nvfp4/unload")
async def unload_nvfp4_model(run_id: str, user: User = Depends(get_current_user), token: str = Depends(oauth2_scheme),
                             db: Session = Depends(get_db)):
    try:
        return await control.unload_model(token, _nvfp4_of(_run(db, run_id)))
    except control.ControlError as e:
        raise _control_failed(e)
