# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: Apache-2.0

"""A run compared with its reference run: their training losses on the same steps.

Two losses at the same step are comparable only when both trainings read the
same number of samples per update over the same number of planned steps: the
same task, samples per update, training rows, epochs or steps, and planned
steps. differences() names what differs; a pair that differs is not compared.
"""

from typing import Any, Dict, List, Optional

# The steps of a window of the comparison, by default
WINDOW = 100


def plan_of(run) -> Optional[Dict[str, Any]]:
    """The run's plan: its training's own once it trains, else Meep²'s plan before it."""
    return ((run.progress or {}).get("plan")) or run.plan


def _decision(plan: Dict[str, Any], name: str) -> Any:
    for decision in plan.get("decisions", []):
        if decision.get("name") == name:
            return decision.get("value")
    return None


def shape(run) -> Dict[str, Any]:
    """What sets the samples a run's training reads at each step, by name; the run must have a plan."""
    plan = plan_of(run)
    task = plan.get("task") or "sft"
    job = run.job or {}
    out = {"task": task}
    if task == "tagging":
        out["subwords per update"] = _decision(plan, "tokens_per_update")
    else:
        out["samples per update"] = _decision(plan, "effective_batch")
    out["training rows"] = ((run.dataset or {}).get("train") or {}).get("rows")
    out["epochs"] = job.get("epochs")
    out["steps asked for"] = job.get("steps")
    out["planned steps"] = _decision(plan, "length")
    return out


def label(run) -> str:
    """A run's name and the start of its id: several runs can share a name."""
    return f"{run.name} ({run.id[:8]})"


def differences(run, reference) -> List[str]:
    """Why the two runs' losses are not comparable step by step: one line per difference, empty when they are."""
    for which in (run, reference):
        if which.kind == "task":
            return [f"{label(which)} is a task run: it trains no loss to compare"]
        if not plan_of(which):
            return [f"{label(which)} has no plan yet: its samples per update are not known"]
    mine, theirs = shape(run), shape(reference)
    return [f"{name}: {mine.get(name)} in {label(run)}, {theirs.get(name)} in {label(reference)}"
            for name in dict.fromkeys([*mine, *theirs]) if mine.get(name) != theirs.get(name)]


def evaluation_differences(run, reference) -> List[str]:
    """Why the two runs' evaluation losses are not comparable: each must evaluate on a set apart from its dataset,
    the same set, version, split and group column. One line per difference, empty when they are comparable."""
    for which in (run, reference):
        if not ((which.evaluation or {}).get("dataset")):
            return [f"{label(which)} evaluates on no evaluation set apart from its dataset"]
    mine, theirs = run.evaluation["dataset"], reference.evaluation["dataset"]
    names = {"id": "evaluation set", "version": "evaluation set version", "split": "evaluation split",
             "group_column": "evaluation group column"}
    return [f"{text}: {mine.get(key)} in {label(run)}, {theirs.get(key)} in {label(reference)}"
            for key, text in names.items() if mine.get(key) != theirs.get(key)]


def at_common_steps(points: List[Dict[str, Any]], reference_points: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The two histories on the steps both logged: each step's two values and their difference (run less
    reference)."""
    theirs = {p["step"]: p["value"] for p in reference_points}
    return [{"step": p["step"], "value": p["value"], "reference_value": theirs[p["step"]],
             "difference": p["value"] - theirs[p["step"]]} for p in points if p["step"] in theirs]


def compare(points: List[Dict[str, Any]], reference_points: List[Dict[str, Any]], window: int) -> Dict[str, Any]:
    """The two loss histories (one value a step) on the steps both logged: the means of each over windows of
    `window` steps (steps 1 to window, then the next window), their difference (run less reference), and the share
    of the common steps where each is lower."""
    mine = {p["step"]: p["value"] for p in points}
    theirs = {p["step"]: p["value"] for p in reference_points}
    common = sorted(set(mine) & set(theirs))
    windows: List[Dict[str, Any]] = []
    for step in common:
        start = ((step - 1) // window) * window + 1
        if not windows or windows[-1]["from"] != start:
            windows.append({"from": start, "to": start + window - 1, "steps": 0, "_mine": 0.0, "_theirs": 0.0})
        current = windows[-1]
        current["steps"] += 1
        current["_mine"] += mine[step]
        current["_theirs"] += theirs[step]
    for current in windows:
        current["mean"] = current.pop("_mine") / current["steps"]
        current["reference_mean"] = current.pop("_theirs") / current["steps"]
        current["difference"] = current["mean"] - current["reference_mean"]
    lower = sum(1 for s in common if mine[s] < theirs[s])
    higher = sum(1 for s in common if mine[s] > theirs[s])
    count = len(common)
    return {
        "window": window,
        "common_steps": count,
        "steps": len(mine),
        "reference_steps": len(theirs),
        "mean_difference": (sum(mine[s] - theirs[s] for s in common) / count) if count else None,
        "lower_share": lower / count if count else None,
        "higher_share": higher / count if count else None,
        "equal_share": (count - lower - higher) / count if count else None,
        "windows": windows,
    }
