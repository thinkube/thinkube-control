# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: MIT

"""A model that discovery stops seeing is downgraded only when its pod is down.

Discovery can miss a serving model; the pod is asked before the model is
downgraded and its deployment scaled to zero.
"""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app.api.llm.schemas import ModelEntry, ModelState
from app.services.llm_backend_discovery import LLMBackendDiscovery
from app.services.llm_model_registry import LLMModelRegistry

MODEL = "nvidia/Qwen3.6-35B-A3B-NVFP4"


@pytest.fixture
def world(monkeypatch):
    registry = LLMModelRegistry.__new__(LLMModelRegistry)
    entry = ModelEntry(id=MODEL, name="35B", server_type=["vllm"], serving_name=MODEL,
                       state=ModelState.available,
                       backend_id="vllm-tkspark/nvidia-qwen3-6-35b-a3b-nvfp4")
    entry._last_available_at = datetime.utcnow() - timedelta(seconds=200)
    registry._models = {MODEL: entry}

    import app.services.llm_backend_discovery as disc
    import app.services.llm_gpu_tracker as trk
    import app.services.llm_pod_manager as pods

    monkeypatch.setattr(disc, "llm_backend_discovery", SimpleNamespace(list_backends=lambda: []))
    released = []
    monkeypatch.setattr(trk, "llm_gpu_tracker", SimpleNamespace(release_allocation=released.append))
    scaled, state = [], {"pod": "ready"}
    monkeypatch.setattr(pods, "llm_pod_manager", SimpleNamespace(
        check_pod_status=lambda t, n, m=None: (state["pod"], ""),
        scale_to_zero=lambda t, n, m=None: scaled.append((t, n, m)),
    ))
    return SimpleNamespace(registry=registry, entry=entry, scaled=scaled, state=state)


@pytest.mark.parametrize("pod", ["ready", "unknown"])
def test_a_model_whose_pod_is_ready_or_unreadable_is_kept(world, pod):
    world.state["pod"] = pod
    world.registry._reconcile_states()
    assert world.entry.state == ModelState.available
    assert world.scaled == []


@pytest.mark.parametrize("pod", ["progressing", "failed", "absent"])
def test_a_model_whose_pod_is_down_is_downgraded_and_scaled_to_zero(world, pod):
    world.state["pod"] = pod
    world.registry._reconcile_states()
    assert world.entry.state == ModelState.deployable
    assert world.scaled == [("vllm", "tkspark", MODEL)]


def test_discovery_keeps_the_status_and_models_of_a_known_pod(monkeypatch):
    import asyncio

    import kubernetes

    from app.api.llm.schemas import BackendEntry
    from app.services.llm_pod_manager import MODEL_LABEL

    pod = SimpleNamespace(
        status=SimpleNamespace(phase="Running", pod_ip="10.0.0.1"),
        spec=SimpleNamespace(node_name="tkspark"),
        metadata=SimpleNamespace(name="vllm-inference-tkspark-m", labels={MODEL_LABEL: "m"}),
    )
    monkeypatch.setattr(kubernetes.config, "load_incluster_config", lambda: None)
    monkeypatch.setattr(kubernetes.client, "CoreV1Api", lambda: SimpleNamespace(
        list_namespaced_pod=lambda ns, label_selector: SimpleNamespace(items=[pod] if ns == "vllm" else []),
    ))

    d = LLMBackendDiscovery.__new__(LLMBackendDiscovery)
    d._backends, d._probe_failures = {}, {}
    d._backends["vllm-tkspark/m"] = BackendEntry(
        id="vllm-tkspark/m", name="vLLM", url="http://10.0.0.1:7860", type="vllm",
        api_path="/v1", status="healthy", models=[MODEL], node="tkspark",
    )
    asyncio.run(d._discover_gateway_pods())
    assert d._backends["vllm-tkspark/m"].status == "healthy"
    assert d._backends["vllm-tkspark/m"].models == [MODEL]
    assert d._backends["vllm-tkspark/m"].name == "vLLM (tkspark, m)"


def test_a_load_is_timed_from_its_own_start():
    """A stamp left by an earlier load that ended available does not time the next load out at once."""
    registry = LLMModelRegistry.__new__(LLMModelRegistry)
    entry = ModelEntry(id=MODEL, name="35B", server_type=["vllm"], serving_name=MODEL, state=ModelState.loading)
    entry._loading_since = datetime.utcnow() - timedelta(hours=3)
    registry._models = {MODEL: entry}
    registry.update_model_state(MODEL, ModelState.available, "vllm-tkspark/m")
    assert entry._loading_since is None
    entry._loading_since = datetime.utcnow() - timedelta(hours=3)
    registry.update_model_state(MODEL, ModelState.loading, "vllm-tkspark/m")
    assert entry._loading_since is None
    stamp = datetime.utcnow()
    entry._loading_since = stamp
    registry.update_model_state(MODEL, ModelState.loading, "vllm-tkspark/m")
    assert entry._loading_since is stamp


def test_a_model_whose_engine_stopped_is_taken_down_at_once_with_the_reason(world, monkeypatch):
    """A pod whose engine exited (its container started again and is not ready) no longer serves the model;
    the grace period for a missed probe does not keep it available."""
    world.entry._last_available_at = None
    import app.services.llm_pod_manager as pods

    monkeypatch.setattr(pods.llm_pod_manager, "check_pod_status",
                        lambda t, n, m=None: ("failed", "Restarted after it stopped: exit 0"))
    world.registry._reconcile_states()
    assert world.entry.state == ModelState.deployable
    assert world.entry.last_error == "The engine stopped on tkspark: Restarted after it stopped: exit 0"
    assert world.scaled == [("vllm", "tkspark", MODEL)]


def test_a_model_taken_down_after_the_grace_period_says_why(world):
    world.state["pod"] = "progressing"
    world.registry._reconcile_states()
    assert world.entry.last_error == "The engine on tkspark did not answer for 120 s and its pod is progressing"


def test_an_engine_started_again_since_the_model_became_available_is_noted(monkeypatch):
    import app.services.llm_pod_manager as pods

    restarts = {"count": 0}
    monkeypatch.setattr(pods, "llm_pod_manager", SimpleNamespace(
        engine_restarts=lambda t, n, m: (restarts["count"], "stopped at 19:50:24 UTC (Completed, exit 0)")))
    entry = ModelEntry(id=MODEL, name="35B", server_type=["vllm"], serving_name=MODEL, state=ModelState.available,
                       backend_id="vllm-tkspark/nvidia-qwen3-6-35b-a3b-nvfp4")
    LLMModelRegistry._note_engine_restarts(MODEL, entry)
    assert entry.last_error is None
    restarts["count"] = 1
    LLMModelRegistry._note_engine_restarts(MODEL, entry)
    assert entry.last_error == ("The engine stopped and its pod started it again, 1 time(s) since the model became "
                                "available; the last stopped at 19:50:24 UTC (Completed, exit 0)")
