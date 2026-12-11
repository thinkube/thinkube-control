# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: Apache-2.0
#
# The script a Forge scoring's job runs at the Scheduler, in the meepsquared
# Python environment, with one or more GPUs of a node. It loads the choice model
# a finished run saved (Meep²'s MeepChooser), answers each question of a split
# of a dataset, and counts the right answers by group. With n GPUs, n processes
# answer, each on its own GPU: process k the rows k, k + n, k + 2n, ..., so each
# one's share holds every group. Each process adds each answer to its own
# part-<k>/answers.jsonl as soon as it is found, and goes on from it if the job
# starts again; every minute the log shows the rows answered and the share right
# so far, from those files. At the end the answers are put back in the rows'
# order in scores/<number>/answers.jsonl, and the counts go to the run's files in
# MLflow, forge/scores-<number>.json, where Forge reads them.
# PARAMETERS, the scoring as app/services/runs.py builds it, is set before it
# from FORGE_PARAMETERS. Each "# %%" line starts a part of it.

# %% Scoring
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pyarrow.parquet as pq
import requests
import thinkube_models as tkm

P = PARAMETERS
S = P["set"]
GPUS = int(P["gpus"])
RUN_DIR = Path.home() / "thinkube" / "models" / "forge" / P["run_id"]
MODEL = RUN_DIR / "output"
OUT = RUN_DIR / "scores" / str(P["number"])
OUT.mkdir(parents=True, exist_ok=True)
MLFLOW_MOUNT = Path.home() / "thinkube" / "mlflow"
print(f"Forge run {P['run_id']} ({P['name']}), scoring {P['number']}: split {S['split']} of {S['name']} "
      f"v{S['version']} ({S['rows']} rows), {GPUS} GPU(s)")

# %% The questions, by the dataset's mapping, shared out among the GPUs
source = MLFLOW_MOUNT / S["path"]
if not source.exists():
    raise FileNotFoundError(f"split {S['split']} of {S['name']} is not at {source}")
cols = S["mapping"]["columns"]
PARTS = [OUT / f"part-{k}" for k in range(GPUS)]
for part in PARTS:
    part.mkdir(exist_ok=True)
files = [(part / "questions.jsonl").open("w") for part in PARTS]
rows = 0
for batch in pq.ParquetFile(source).iter_batches(batch_size=10_000):
    for row in batch.to_pylist():
        item = {"prompt": row[cols["prompt"]], "candidates": list(row[cols["candidates"]]),
                "right": [bool(x) for x in row[cols["right"]]]}
        if cols.get("none"):
            item["none"] = int(row[cols["none"]])
        if S["group_column"]:
            item["group"] = str(row[S["group_column"]])
        files[rows % GPUS].write(json.dumps(item, default=str) + "\n")
        rows += 1
for f in files:
    f.close()
if rows != S["rows"]:
    raise ValueError(f"split {S['split']} of {S['name']} has {rows} rows, not the {S['rows']} Datasets counts")
print(f"{rows} questions, {', '.join(str(len(range(k, rows, GPUS))) for k in range(GPUS))} per GPU")

# %% Answer and count: one process on each GPU
from meepsquared.chooser import progress_text  # noqa: E402

# Each process sees only its own GPU, loads the model on it, and scores its part into the part's folder
WORKER = """
import sys
import meepsquared as m2
model, base, questions, out = sys.argv[1:5]
m2.MeepChooser.from_pretrained(model, model=base).score(questions, out)
"""
base_path = str(tkm.mirrored_model_path(P["base_model"]))
# The pod holds only the job's GPUs (the Scheduler's NVIDIA_VISIBLE_DEVICES), numbered from 0 inside it
import torch  # noqa: E402

if torch.cuda.device_count() != GPUS:
    raise RuntimeError(f"the job sees {torch.cuda.device_count()} GPUs, not the {GPUS} it asked for")
workers = []
for k, part in enumerate(PARTS):
    env = {**os.environ, "CUDA_VISIBLE_DEVICES": str(k)}
    workers.append(subprocess.Popen([sys.executable, "-u", "-c", WORKER, str(MODEL), base_path,
                                     str(part / "questions.jsonl"), str(part)], env=env))


def answered():
    """Each part's answers so far, from its answers.jsonl; a line still being written is left out."""
    found = []
    for part in PARTS:
        path = part / "answers.jsonl"
        mine = []
        if path.is_file():
            for line in path.read_text().split("\n"):
                try:
                    mine.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
        found.append(mine)
    return found


def counted(found):
    counts = {}
    for mine in found:
        for a in mine:
            c = counts.setdefault(a["group"], {"right": 0, "of": 0})
            c["right"] += int(a["right"])
            c["of"] += 1
    return dict(sorted(counts.items()))


began = time.time()
while any(w.poll() is None for w in workers):
    failed = [(k, w.returncode) for k, w in enumerate(workers) if w.returncode not in (None, 0)]
    if failed:
        for w in workers:
            if w.poll() is None:
                w.terminate()
        raise RuntimeError(f"the process of GPU {failed[0][0]} ended with code {failed[0][1]}; the answers so far "
                           f"stay in {OUT}/part-*/answers.jsonl, and a new start goes on from them")
    time.sleep(60)
    counts = counted(answered())
    done = sum(c["of"] for c in counts.values())
    print(f"{done} of {rows} answered, {time.time() - began:.0f} s; right so far: {progress_text(counts)}",
          flush=True)
failed = [(k, w.returncode) for k, w in enumerate(workers) if w.returncode != 0]
if failed:
    raise RuntimeError(f"the process of GPU {failed[0][0]} ended with code {failed[0][1]}; the answers so far "
                       f"stay in {OUT}/part-*/answers.jsonl, and a new start goes on from them")

# The answers back in the rows' order: row i is answer i // n of part i % n
found = answered()
if sum(len(mine) for mine in found) != rows:
    raise RuntimeError(f"the parts hold {sum(len(mine) for mine in found)} answers, not {rows}")
with (OUT / "answers.jsonl").open("w") as f:
    for i in range(rows):
        f.write(json.dumps(found[i % GPUS][i // GPUS]) + "\n")
scores = counted(found)
right = sum(s["right"] for s in scores.values())
total = sum(s["of"] for s in scores.values())
for group, s in scores.items():
    print(f"{group}: {s['right']} of {s['of']} right ({s['right'] / s['of']:.1%})")
print(f"All: {right} of {total} right ({right / total:.1%}); answers in {OUT / 'answers.jsonl'}")

# %% The counts, to the run's files in MLflow
# MLflow answers 401 to a token whose issue time is ahead of its own clock (Keycloak runs on another node): the
# upload is made again with a new token, 2 seconds later, up to 5 times
SENT = OUT / P["scores_file"]
SENT.write_text(json.dumps({"scores": scores, "answers": str(OUT / "answers.jsonl")}))
for attempt in range(1, 6):
    try:
        tkm._mlflow_client().log_artifact(P["mlflow_run_id"], str(SENT), "forge")
        break
    except requests.exceptions.HTTPError as e:
        if e.response is None or e.response.status_code != 401 or attempt == 5:
            raise
        print(f"MLflow refused {SENT.name}, attempt {attempt} of 5: {e}", flush=True)
        time.sleep(2)
print(f"Sent {P['scores_file']} to the run's files")
