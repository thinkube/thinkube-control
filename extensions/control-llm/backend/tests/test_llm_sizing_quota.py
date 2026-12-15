#!/usr/bin/env python3

# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: MIT

"""A plan on unified memory never asks for a pod limit the namespace quota refuses.

The memory quota of a GPU component's namespace is LLM_UMA_AI_BUDGET_GB at
most. A plan whose pod limit is above it would be refused by Kubernetes
with no pod to report, and the model would wait as loading until its
deadline; the plan refuses it at once and says why.
"""

import asyncio

import pytest

from app.api.llm.schemas import GPUNode
from app.services.llm_gpu_tracker import LLMGPUTracker, UMA_AI_BUDGET_GB

TOTAL_GB = 122.0  # a DGX Spark's unified memory


@pytest.fixture
def tracker(monkeypatch):
    t = LLMGPUTracker.__new__(LLMGPUTracker)
    t._memory_threshold = 0.85
    t._allocations = {}
    t._gpu_nodes = {"tkspark": GPUNode(
        name="tkspark", total_slots=4, available_slots=4, total_memory_gb=TOTAL_GB,
        used_memory_gb=0.0, arch="uma", is_uma=True,
    )}

    async def no_metrics(node_name):
        return None

    async def total(node, metrics):
        return TOTAL_GB, True

    monkeypatch.setattr(t, "fetch_node_metrics", no_metrics)
    monkeypatch.setattr(t, "_effective_total_gb", total)
    return t


def test_a_pod_limit_above_the_quota_is_refused_with_the_reason(tracker):
    # 72.6 GiB of weights: the vLLM overhead floor raises the share to 0.79.
    plan = asyncio.run(tracker.plan_sizing("tkspark", 77.1, 1, weight_gb=72.6))
    assert plan["pod_mem_limit_gb"] > UMA_AI_BUDGET_GB
    assert plan["fits"] is False
    assert "namespace quota" in plan["reason"]


def test_a_calibrated_share_under_the_quota_fits(tracker):
    plan = asyncio.run(tracker.plan_sizing("tkspark", 84.0, 1, weight_gb=74.7, share_gb=83.7))
    assert plan["pod_mem_limit_gb"] <= UMA_AI_BUDGET_GB
    assert plan["fits"] is True


def test_a_plan_says_the_memory_the_engine_takes_with_its_share(tracker):
    plan = asyncio.run(tracker.plan_sizing("tkspark", 35.0, 1, weight_gb=27.0))
    assert plan["engine_gb"] == round(plan["gpu_memory_utilization"] * TOTAL_GB, 2)
    assert plan["engine_gb"] > 35.0


def test_the_room_on_gpus_with_memory_of_their_own_is_what_each_reports_free():
    from app.services.llm_gpu_tracker import _measured_room_gb

    # tkamd2: GPU 0 holds the heads pod (21,927 MiB in use), GPU 1 is empty; 5% of each is kept free
    metrics = {"gpus": [{"memory_total_mb": 24576.0, "memory_used_mb": 21927.0},
                        {"memory_total_mb": 24576.0, "memory_used_mb": 1.0}]}
    assert _measured_room_gb(metrics, "discrete", 48.0, 0.0) == 24.2


def test_the_room_on_unified_memory_is_the_available_memory_within_the_budget():
    from app.services.llm_gpu_tracker import _measured_room_gb

    gib = 1024 ** 3
    assert _measured_room_gb({"gpu_allocatable_bytes": 21 * gib}, "uma", 96.0, 40.0) == 21.0
    assert _measured_room_gb({"gpu_allocatable_bytes": 60 * gib}, "uma", 96.0, 50.0) == 46.0


def test_a_server_that_takes_its_share_fits_only_where_the_share_does(tracker):
    from app.api.llm.schemas import GPUAllocation

    # Qwen4 holds 80.3 GiB of tkspark's 96 GiB budget; a 0.5 GiB model is estimated at 4 GiB, and vLLM is given
    # at least its weights and 24 GiB of working memory
    tracker._allocations = {"tkspark": [GPUAllocation(model_id="Qwen/Qwen4-35B-A3B-FP8",
                                                      backend_id="vllm-tkspark/qwen-qwen4-35b-a3b-fp8",
                                                      node_name="tkspark", estimated_memory_gb=80.3, slots=0)]}
    alone = asyncio.run(tracker.plan_sizing("tkspark", 4.0, 1, weight_gb=0.5))
    shared = asyncio.run(tracker.plan_sizing("tkspark", 4.0, 1, weight_gb=0.5, takes_share=True))
    assert alone["fits"] is True
    assert shared["fits"] is False and f"needs ~{shared['engine_gb']:.1f} GB" in shared["reason"]


def test_on_unified_memory_the_pod_limit_holds_the_host_cache_beside_the_share(tracker):
    # The caller counts the cache in the target; a share larger than the target still leaves room for it
    plan = asyncio.run(tracker.plan_sizing("tkspark", 12.0, 1, weight_gb=0.5, host_cache_gb=8))
    assert plan["pod_mem_limit_gb"] >= round(plan["engine_gb"] + 8)


def test_a_loads_own_share_and_pod_limit_replace_the_planned_ones(tracker):
    # Qwen4-35B-A3B-FP8 on the GB10: the plan gave 0.66, and vLLM counted 35.5 GiB of the node's other memory
    # as its own; the load sets 0.80, books its 66 GiB alone, and keeps its pod within the quota
    plan = asyncio.run(tracker.plan_sizing("tkspark", 66.0, 1, weight_gb=36.5, utilization=0.80, pod_mem_gb=80))
    assert plan["gpu_memory_utilization"] == 0.80
    assert plan["pod_mem_limit_gb"] == 80
    assert plan["fits"] is True


def test_a_loads_own_pod_limit_above_the_quota_is_refused(tracker):
    plan = asyncio.run(tracker.plan_sizing("tkspark", 66.0, 1, weight_gb=36.5, pod_mem_gb=200))
    assert plan["fits"] is False
    assert "namespace quota" in plan["reason"]


def test_a_loads_own_share_replaces_a_calibrated_one(tracker):
    plan = asyncio.run(tracker.plan_sizing("tkspark", 84.0, 1, weight_gb=74.7, share_gb=83.7, utilization=0.75))
    assert plan["gpu_memory_utilization"] == 0.75
