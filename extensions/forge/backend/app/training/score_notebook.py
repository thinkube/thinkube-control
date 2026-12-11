# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: Apache-2.0
#
# The script a Forge scoring's job runs at the Scheduler, in the meepsquared
# Python environment, with one GPU of a node. It loads the choice model a
# finished run saved (Meep²'s MeepChooser), answers each question of a split of
# a dataset, and counts the right answers by group. Each row's answer goes to
# the run's folder, scores/<number>/answers.jsonl, as soon as it is found, and
# every 100 rows the log shows the share right so far; the counts go to the run's
# files in MLflow, forge/scores-<number>.json, where Forge reads them.
# PARAMETERS, the scoring as app/services/runs.py builds it, is set before it
# from FORGE_PARAMETERS. Each "# %%" line starts a part of it.

# %% Scoring
import json
import time
from pathlib import Path

import pyarrow.parquet as pq
import requests
import thinkube_models as tkm

P = PARAMETERS
S = P["set"]
RUN_DIR = Path.home() / "thinkube" / "models" / "forge" / P["run_id"]
MODEL = RUN_DIR / "output"
OUT = RUN_DIR / "scores" / str(P["number"])
OUT.mkdir(parents=True, exist_ok=True)
MLFLOW_MOUNT = Path.home() / "thinkube" / "mlflow"
print(f"Forge run {P['run_id']} ({P['name']}), scoring {P['number']}: split {S['split']} of {S['name']} "
      f"v{S['version']} ({S['rows']} rows)")

# %% The questions, by the dataset's mapping
source = MLFLOW_MOUNT / S["path"]
if not source.exists():
    raise FileNotFoundError(f"split {S['split']} of {S['name']} is not at {source}")
cols = S["mapping"]["columns"]
QUESTIONS = OUT / "questions.jsonl"
with QUESTIONS.open("w") as f:
    for batch in pq.ParquetFile(source).iter_batches(batch_size=10_000):
        for row in batch.to_pylist():
            item = {"prompt": row[cols["prompt"]], "candidates": list(row[cols["candidates"]]),
                    "right": [bool(x) for x in row[cols["right"]]]}
            if cols.get("none"):
                item["none"] = int(row[cols["none"]])
            if S["group_column"]:
                item["group"] = str(row[S["group_column"]])
            f.write(json.dumps(item, default=str) + "\n")
print(f"{S['rows']} questions in {QUESTIONS}")

# %% Answer and count
import meepsquared as m2
from meepsquared.chooser import progress_text

chooser = m2.MeepChooser.from_pretrained(MODEL, model=tkm.mirrored_model_path(P["base_model"]))
began = time.time()


def progress(done, counts):
    # Each answer is in answers.jsonl as soon as it is found; every 100 rows, the share right so far
    if done % 100 == 0 or done == S["rows"]:
        print(f"{done} of {S['rows']} answered, {time.time() - began:.0f} s; right so far: "
              f"{progress_text(counts)}", flush=True)


scores = chooser.score(str(QUESTIONS), OUT, progress)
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
