# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: MIT

"""A pod that serves several models starts empty when it starts again: the models it served are loaded on it again.

The heads pod is one: its parts are loaded through its /admin routes, not from its Deployment, so a restarted
container answers /health and lists no part.
"""

import asyncio
from types import SimpleNamespace as NS

import pytest

from app.api.llm.schemas import ModelEntry, ModelState
from app.services import llm_lifecycle as lifecycle_module
from app.services.llm_backend_types import BackendType
from app.services.llm_model_registry import LLMModelRegistry

PART = "kubexlat/ja-seg"
BACKEND = "heads-tkspark"
URL = "http://10.244.4.9:8000"


@pytest.fixture
def world(monkeypatch, llm_backend_types_installed):
    llm_backend_types_installed["heads"] = BackendType(
        type="heads", display_name="Heads", namespace="heads", deployment="heads-inference", port=8000,
        api_path="/v1", health_path="/health", driver="shared-pod", tier="performance")

    import app.services.llm_backend_discovery as disc
    import app.services.llm_gpu_tracker as trk
    import app.services.llm_model_registry as reg

    registry = LLMModelRegistry.__new__(LLMModelRegistry)
    entry = ModelEntry(id=PART, name="ja-seg", server_type=["heads"], serving_name=PART,
                       state=ModelState.available, backend_id=BACKEND)
    registry._models = {PART: entry}
    monkeypatch.setattr(reg, "llm_model_registry", registry)

    pod = NS(id=BACKEND, type="heads", status="healthy", models=[], model_context={}, url=URL, node="tkspark")
    monkeypatch.setattr(disc, "llm_backend_discovery", NS(list_backends=lambda: [pod],
                                                          get_backend=lambda b: pod if b == BACKEND else None))
    released = []
    # The part's allocation is recorded already: a part the pod lists keeps it
    monkeypatch.setattr(trk, "llm_gpu_tracker", NS(release_allocation=released.append,
                                                   get_eviction_candidates=lambda: [NS(model_id=PART)]))
    return NS(registry=registry, entry=entry, pod=pod, released=released)


def test_a_part_a_healthy_pod_no_longer_lists_is_loaded_again(world, monkeypatch):
    again = []
    monkeypatch.setattr(lifecycle_module, "llm_lifecycle", NS(load_again_shared=again.append))
    world.registry._reconcile_states()
    assert again == [PART]


def test_a_part_the_pod_lists_is_left_alone(world, monkeypatch):
    again = []
    monkeypatch.setattr(lifecycle_module, "llm_lifecycle", NS(load_again_shared=again.append))
    world.pod.models = [PART]
    world.registry._reconcile_states()
    assert again == []
    assert world.entry.state == ModelState.available


def test_a_pod_that_does_not_answer_gives_no_load(world, monkeypatch):
    """A pod that is down is not loaded into: the grace period and the pod's state decide, as before."""
    again = []
    monkeypatch.setattr(lifecycle_module, "llm_lifecycle", NS(load_again_shared=again.append))
    world.pod.status = "unhealthy"
    world.registry._reconcile_states()
    assert again == []


def fake_client(answer):
    posted = []

    class Client:
        def __init__(self, timeout):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, json):
            posted.append((url, json))
            return answer

    return Client, posted


def load_again(monkeypatch, answer):
    client, posted = fake_client(answer)
    monkeypatch.setattr(lifecycle_module.httpx, "AsyncClient", client)
    manager = lifecycle_module.LLMLifecycleManager()

    async def run():
        manager.load_again_shared(PART)
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    asyncio.run(run())
    return posted


def test_the_pod_is_asked_for_the_part_and_the_part_is_available(world, monkeypatch):
    posted = load_again(monkeypatch, NS(status_code=200, text="{}"))
    assert posted == [(f"{URL}/admin/models", {"model_id": PART})]
    assert world.entry.state == ModelState.available
    assert world.entry.backend_id == BACKEND
    assert world.released == []


def test_a_pod_that_refuses_the_part_leaves_it_deployable_with_its_reason(world, monkeypatch):
    load_again(monkeypatch, NS(status_code=409, text="not enough GPU memory"))
    assert world.entry.state == ModelState.deployable
    assert "HTTP 409: not enough GPU memory" in world.entry.last_error
    assert world.released == [PART]
