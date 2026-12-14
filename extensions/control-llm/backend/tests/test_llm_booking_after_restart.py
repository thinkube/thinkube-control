# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: MIT

"""A model a pod serves is booked for the context the pod serves.

A gateway that started again finds the models its pods serve and books their memory. It did not plan their
loads, so it reads the context each pod serves (MAX_CONTEXT_LENGTH on its Deployment) and books what a load
with that context plans; the model's longest context would book far more than the pod takes.
"""

from types import SimpleNamespace

import pytest

from app.api.llm.schemas import ModelEntry, ModelState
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
    booked, asked = [], []
    tracker = SimpleNamespace(get_eviction_candidates=lambda: [],
                              record_allocation=lambda model_id, backend_id, gb, **k: booked.append((model_id, gb)))
    monkeypatch.setattr(pods, "llm_pod_manager", SimpleNamespace(
        gpu_slots_of=lambda t, n, m: 0,
        served_context=lambda t, n, m: asked.append((t, n, m)) or 32768))
    return SimpleNamespace(registry=registry, tracker=tracker, booked=booked, asked=asked)


def test_a_pod_this_gateway_did_not_load_is_booked_for_the_context_it_serves(world):
    lifecycle = SimpleNamespace(planned_memory_gb=lambda model_id: None,
                                booked_memory_gb=lambda e, context, node: {(32768, "tkspark"): 40.5}[(context, node)])
    world.registry._sync_gpu_allocation(MODEL, BACKEND, world.tracker, lifecycle)
    assert world.asked == [("vllm", "tkspark", MODEL)]
    assert world.booked == [(MODEL, 40.5)]


def test_a_pod_this_gateway_loaded_is_booked_as_its_load_planned(world):
    lifecycle = SimpleNamespace(planned_memory_gb=lambda model_id: 52.0)
    world.registry._sync_gpu_allocation(MODEL, BACKEND, world.tracker, lifecycle)
    assert world.asked == [] and world.booked == [(MODEL, 52.0)]


def test_the_booking_of_a_served_context_is_below_the_longest_contexts(monkeypatch):
    import app.services.llm_gpu_tracker as trk

    monkeypatch.setattr(trk, "llm_gpu_tracker", SimpleNamespace(memory_type=lambda node: "uma"))
    manager = LLMLifecycleManager()
    served = manager.booked_memory_gb(entry(), 32768, "tkspark")
    assert served == manager._estimate_memory(entry(), 32768)
    assert served < manager._estimate_memory(entry())


def test_a_pod_without_its_context_says_so(monkeypatch):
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
        manager.served_context("vllm", "tkspark", MODEL)
    container.env.append(SimpleNamespace(name="MAX_CONTEXT_LENGTH", value="32768"))
    assert manager.served_context("vllm", "tkspark", MODEL) == 32768
