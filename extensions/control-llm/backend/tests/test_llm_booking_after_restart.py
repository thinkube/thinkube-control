# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: MIT

"""A model a pod serves is booked for what the pod was started with.

A gateway that started again finds the models its pods serve and books their memory. It did not plan their
loads, so it reads from each pod's Deployment the context it serves (MAX_CONTEXT_LENGTH) and the share of the
GPU's memory its server was given (VLLM_GPU_MEMORY_UTILIZATION), and books what a load with that context plans,
or the share when its server takes it and it is larger. The model's longest context would book far more than
the pod takes, and the context alone far less than vLLM's share.
"""

import dataclasses
from types import SimpleNamespace

import pytest

from app.api.llm.schemas import ModelEntry, ModelState
from app.services.llm_backend_types import llm_backend_types
from app.services.llm_lifecycle import LLMLifecycleManager
from app.services.llm_model_registry import LLMModelRegistry
from app.services.llm_pod_manager import LLMPodManager, model_slug

MODEL = "Qwen/Qwen4-35B-A3B-FP8"
BACKEND = f"vllm-tkspark/{model_slug(MODEL)}"


def entry():
    return ModelEntry(id=MODEL, name="Qwen4", server_type=["vllm"], serving_name=MODEL, state=ModelState.available,
                      backend_id=BACKEND, quantization="FP8", params_b=35.0, active_params_b=3.0,
                      context_length=262144)


@pytest.fixture
def world(monkeypatch):
    import app.services.llm_pod_manager as pods

    registry = LLMModelRegistry.__new__(LLMModelRegistry)
    registry._models = {MODEL: entry()}
    booked, measured = [], {"tkspark": 121.7}
    tracker = SimpleNamespace(
        get_eviction_candidates=lambda: [],
        record_allocation=lambda model_id, backend_id, gb, **k: booked.append((model_id, gb)),
        engine_memory_gb=lambda node, share, gpus: (round(share * measured[node] * gpus, 2)
                                                    if node in measured else None))
    settings = {"context": 32768, "share": 0.66, "tensor_parallel": 1}
    monkeypatch.setattr(pods, "llm_pod_manager", SimpleNamespace(
        gpu_slots_of=lambda t, n, m: 0, served_settings=lambda t, n, m: settings))
    plans = {}
    lifecycle = SimpleNamespace(
        planned_memory_gb=lambda model_id: None,
        booked_memory_gb=lambda e, context, node, engine_gb=None, backend_type=None: plans.setdefault(
            "asked", (context, node, engine_gb)) and 40.5)
    return SimpleNamespace(registry=registry, tracker=tracker, booked=booked, measured=measured, settings=settings,
                           plans=plans, lifecycle=lifecycle)


def vllm_takes_its_share(monkeypatch):
    vllm = dataclasses.replace(llm_backend_types.require("vllm"), gpu_memory_share=True)
    monkeypatch.setattr(llm_backend_types, "_types", {**llm_backend_types._types, "vllm": vllm})


def sync(world, lifecycle=None):
    world.registry._sync_gpu_allocation(MODEL, BACKEND, world.tracker, lifecycle or world.lifecycle)


def test_a_pod_this_gateway_did_not_load_is_booked_for_its_context_and_its_servers_share(world, monkeypatch):
    vllm_takes_its_share(monkeypatch)
    sync(world)
    assert world.plans["asked"] == (32768, "tkspark", 80.32)
    assert world.booked == [(MODEL, 40.5)]


def test_the_share_of_a_server_that_does_not_take_it_is_not_booked(world):
    sync(world)
    assert world.plans["asked"] == (32768, "tkspark", None)


def test_a_share_on_a_node_not_measured_yet_is_booked_at_the_next_pass(world, monkeypatch):
    vllm_takes_its_share(monkeypatch)
    world.measured.clear()
    sync(world)
    assert world.booked == []
    world.measured["tkspark"] = 121.7
    sync(world)
    assert world.booked == [(MODEL, 40.5)]


def test_a_pod_this_gateway_loaded_is_booked_as_its_load_planned(world):
    sync(world, SimpleNamespace(planned_memory_gb=lambda model_id: 52.0))
    assert world.booked == [(MODEL, 52.0)]


def test_the_booking_is_the_plan_for_the_served_context_or_the_share_when_larger(monkeypatch):
    import app.services.llm_gpu_tracker as trk

    monkeypatch.setattr(trk, "llm_gpu_tracker", SimpleNamespace(memory_type=lambda node: "uma"))
    manager = LLMLifecycleManager()
    served = manager.booked_memory_gb(entry(), 32768, "tkspark")
    assert served == manager._estimate_memory(entry(), 32768)
    assert served < manager._estimate_memory(entry())
    assert manager.booked_memory_gb(entry(), 32768, "tkspark", engine_gb=80.32) == 80.32
    assert manager.booked_memory_gb(entry(), 32768, "tkspark", engine_gb=1.0) == served


def test_a_pod_is_read_for_its_context_share_and_gpus(monkeypatch):
    from kubernetes import client, config

    container = SimpleNamespace(env=[SimpleNamespace(name="MODEL_ID", value=MODEL)])
    deployment = SimpleNamespace(spec=SimpleNamespace(template=SimpleNamespace(spec=SimpleNamespace(
        containers=[container]))))
    monkeypatch.setattr(config, "load_incluster_config", lambda: None)
    monkeypatch.setattr(client, "AppsV1Api", lambda: SimpleNamespace(
        read_namespaced_deployment=lambda name, namespace: deployment))
    manager = LLMPodManager.__new__(LLMPodManager)
    monkeypatch.setattr(manager, "_get_namespace", lambda t: "vllm")
    monkeypatch.setattr(manager, "_make_deployment_name", lambda t, n, m: "vllm-inference-tkspark-qwen4")
    with pytest.raises(ValueError, match="vllm-inference-tkspark-qwen4 has no MAX_CONTEXT_LENGTH"):
        manager.served_settings("vllm", "tkspark", MODEL)
    container.env.append(SimpleNamespace(name="MAX_CONTEXT_LENGTH", value="32768"))
    assert manager.served_settings("vllm", "tkspark", MODEL) == {"context": 32768, "share": None,
                                                                "tensor_parallel": 1, "booked_gb": None}
    container.env += [SimpleNamespace(name="VLLM_GPU_MEMORY_UTILIZATION", value="0.66"),
                      SimpleNamespace(name="TENSOR_PARALLEL_SIZE", value="2")]
    assert manager.served_settings("vllm", "tkspark", MODEL) == {"context": 32768, "share": 0.66,
                                                                "tensor_parallel": 2, "booked_gb": None}
    container.env.append(SimpleNamespace(name="BOOKED_MEMORY_GB", value="66.0"))
    assert manager.served_settings("vllm", "tkspark", MODEL)["booked_gb"] == 66.0


def test_the_share_is_of_the_memory_the_node_reported():
    from app.services.llm_gpu_tracker import LLMGPUTracker

    tracker = LLMGPUTracker.__new__(LLMGPUTracker)
    tracker._gpu_nodes = {"tkspark": SimpleNamespace(is_uma=True, arch="uma"),
                          "tkamd2": SimpleNamespace(is_uma=False, arch="discrete")}
    tracker._measured_memory = {}
    assert tracker.engine_memory_gb("tkspark", 0.66, 1) is None
    tracker._measured_memory = {"tkspark": {"uma": 121.7, "per_gpu": 0.0}, "tkamd2": {"uma": 125.0, "per_gpu": 24.0}}
    assert tracker.engine_memory_gb("tkspark", 0.66, 1) == 80.32
    assert tracker.engine_memory_gb("tkamd2", 0.5, 2) == 24.0


def test_a_node_marked_uma_by_its_arch_is_uma():
    from app.services.llm_gpu_tracker import LLMGPUTracker

    tracker = LLMGPUTracker.__new__(LLMGPUTracker)
    tracker._gpu_nodes = {"tkspark": SimpleNamespace(is_uma=False, arch="uma"),
                          "tkamd2": SimpleNamespace(is_uma=False, arch="discrete")}
    assert tracker.is_uma("tkspark") and tracker.memory_type("tkspark") == "uma"
    assert not tracker.is_uma("tkamd2")
    assert not tracker.is_uma("tkamd1")


def test_a_pod_whose_load_set_its_memory_is_booked_for_that_memory(world, monkeypatch):
    vllm_takes_its_share(monkeypatch)
    world.settings["booked_gb"] = 66.0
    sync(world)
    assert world.booked == [(MODEL, 66.0)]
    assert "asked" not in world.plans
