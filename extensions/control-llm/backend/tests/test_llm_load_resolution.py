# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: MIT

"""How load_llm_model resolves the backend, the node and the default context."""

import asyncio
from types import SimpleNamespace

import pytest

import app.services.llm_lifecycle as lifecycle_module
from app.api.llm.schemas import ModelState
from app.services.llm_lifecycle import llm_lifecycle


def entry(**overrides):
    base = dict(
        id="Qwen/Qwen3-8B", role="primary", server_type=["vllm"], state=ModelState.deployable,
        context_length=131072, params_b=8.2, active_params_b=None, quantization="BF16", size="~16GB",
        backend_id=None, calibration=None, task="text-generation",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def node(name, remaining, slots=1, cc="8.6"):
    return SimpleNamespace(name=name, ai_remaining_gb=remaining, available_slots=slots, compute_capability=cc)


@pytest.fixture
def world(monkeypatch):
    """A registry with one model, two discovered backends, two GPU nodes, and a sizing rule."""
    model = entry()
    backends = {
        "vllm-tkspark": SimpleNamespace(id="vllm-tkspark", type="vllm", node="tkspark"),
        "ollama-tkamd2": SimpleNamespace(id="ollama-tkamd2", type="ollama", node="tkamd2"),
    }
    state = {"fits_up_to_gb": 1000.0, "nodes": [node("tkamd2", 20.0), node("tkspark", 66.0)]}

    monkeypatch.setattr(lifecycle_module, "llm_model_registry", SimpleNamespace(get_model=lambda mid: model), raising=False)
    import app.services.llm_model_registry as reg
    monkeypatch.setattr(reg, "llm_model_registry", SimpleNamespace(get_model=lambda mid: model, update_model_state=lambda *a, **k: None))
    import app.services.llm_backend_discovery as disc
    monkeypatch.setattr(disc, "llm_backend_discovery", SimpleNamespace(
        get_backend=lambda bid: backends.get(bid), list_backends=lambda: list(backends.values())))
    import app.services.llm_gpu_tracker as trk

    async def get_status():
        return SimpleNamespace(nodes=state["nodes"])

    async def plan_sizing(node_name, target_gb, gpu_count=1, weight_gb=None, share_gb=None, estimate_binds=True,
                          takes_share=False, host_cache_gb=0, pod_peak_gb=None, utilization=None, pod_mem_gb=None):
        return {"fits": target_gb <= state["fits_up_to_gb"], "reason": "ok"}

    gpu_nodes = {"tkamd2", "tkspark"}

    async def check_can_load(estimated, node_name=None, measured=False):
        return True, ""

    monkeypatch.setattr(trk, "llm_gpu_tracker", SimpleNamespace(
        get_status=get_status, plan_sizing=plan_sizing, is_uma=lambda n: n == "tkspark",
        memory_type=lambda n: "uma" if n == "tkspark" else "discrete",
        check_can_load=check_can_load, node_names=lambda: sorted(gpu_nodes),
        get_node=lambda n: SimpleNamespace(
            per_gpu_vram_gb=24.0, gpu_count=1, gpu_product="GPU",
            compute_capability="12.1" if n == "tkspark" else "8.6",
        ) if n in gpu_nodes else None))
    monkeypatch.setattr(llm_lifecycle, "_gpus_needed", lambda est, n: 1)

    captured = {}

    async def fake_performance(model_id, backend=None, node=None, max_context_length=None, num_speculative_tokens=None,
                               gpus=None, overrides=None):
        captured.update(backend=backend, node=node, context=max_context_length)
        return SimpleNamespace(model_id=model_id, state=ModelState.loading, message="captured")

    async def fake_ollama(model_id, backend_type, keep_alive, node, max_context_length=None):
        captured.update(backend=backend_type, node=node, context=max_context_length)
        return SimpleNamespace(model_id=model_id, state=ModelState.loading, message="captured")

    monkeypatch.setattr(llm_lifecycle, "_load_performance", fake_performance)
    monkeypatch.setattr(llm_lifecycle, "_load_ollama", fake_ollama)
    import app.services.llm_pod_manager as pods
    state["excluded"] = set()
    monkeypatch.setattr(pods.llm_pod_manager, "node_refusal", lambda backend_type, node_name: (
        f"vLLM pods cannot run on {node_name}: its Deployment requires kubernetes.io/arch In ['amd64']"
        if node_name in state["excluded"] else None))
    return SimpleNamespace(model=model, state=state, captured=captured)


def test_a_backend_id_names_its_type_and_node(world):
    asyncio.run(llm_lifecycle.load_model("Qwen/Qwen3-8B", backend="vllm-tkspark"))
    assert world.captured["backend"] == "vllm"
    assert world.captured["node"] == "tkspark"


def test_an_unknown_backend_is_refused_with_the_accepted_forms(world):
    result = asyncio.run(llm_lifecycle.load_model("Qwen/Qwen3-8B", backend="vllm-nowhere"))
    assert result.state == ModelState.deployable
    assert "vllm-nowhere" in result.message
    assert "vllm-tkspark" in result.message and "ollama-tkamd2" in result.message
    assert world.captured == {}


def test_without_a_node_the_node_with_most_memory_left_is_used(world):
    asyncio.run(llm_lifecycle.load_model("Qwen/Qwen3-8B"))
    assert world.captured["node"] == "tkspark"
    world.state["nodes"] = [node("tkamd2", 20.0), node("tkspark", 66.0, slots=0)]
    world.captured.clear()
    asyncio.run(llm_lifecycle.load_model("Qwen/Qwen3-8B"))
    assert world.captured["node"] == "tkamd2"


def test_the_default_context_is_the_largest_that_fits(world):
    asyncio.run(llm_lifecycle.load_model("Qwen/Qwen3-8B", node="tkspark"))
    assert world.captured["context"] == 32768
    # Only the smallest estimate fits: an 8B model at 8k tokens is well under 20 GB, at 16k is not.
    world.state["fits_up_to_gb"] = llm_lifecycle._estimate_memory(world.model, 8192) + 0.1
    world.captured.clear()
    asyncio.run(llm_lifecycle.load_model("Qwen/Qwen3-8B", node="tkspark"))
    assert world.captured["context"] == 8192


def test_the_model_window_caps_the_default(world):
    world.model.context_length = 4096
    asyncio.run(llm_lifecycle.load_model("Qwen/Qwen3-8B", node="tkspark"))
    assert world.captured["context"] == 4096


def test_an_explicit_context_is_kept(world):
    asyncio.run(llm_lifecycle.load_model("Qwen/Qwen3-8B", node="tkspark", max_context_length=65536))
    assert world.captured["context"] == 65536


def test_a_type_on_a_node_needs_no_running_pod(world):
    """'vllm-tkamd2' names vLLM on tkamd2 even when no vLLM pod runs there yet."""
    asyncio.run(llm_lifecycle.load_model("Qwen/Qwen3-8B", backend="vllm-tkamd2"))
    assert world.captured["backend"] == "vllm"
    assert world.captured["node"] == "tkamd2"


def test_a_second_model_on_a_node_gets_its_own_backend(world, monkeypatch):
    """Another model loaded on the node does not refuse the load: the memory plan decides."""
    import app.services.llm_model_registry as reg
    import app.services.llm_pod_manager as pods

    other = entry(id="Qwen/Qwen3-8B", state=ModelState.available, backend_id="vllm-tkspark/qwen-qwen3-8b")
    mine = entry(id="Qwen/Qwen3.5-4B", stop_tokens=None, reasoning_format=None, tool_use=False,
                 tool_call_parser=None, speculative_config=None, enforce_eager=False)
    models = {"Qwen/Qwen3-8B": other, "Qwen/Qwen3.5-4B": mine}
    monkeypatch.setattr(reg, "llm_model_registry", SimpleNamespace(
        get_model=lambda mid: models.get(mid), list_models=lambda: list(models.values()),
        update_model_state=lambda *a, **k: None))
    monkeypatch.setattr(llm_lifecycle, "_load_performance", type(llm_lifecycle)._load_performance.__get__(llm_lifecycle))

    async def no_measure(e):
        return None

    async def no_drafter(e):
        return None, None

    ensured = []

    async def ensure_pod(backend_type, node, **kwargs):
        ensured.append((backend_type, node, kwargs.get("model_id")))
        return True, None

    monkeypatch.setattr(llm_lifecycle, "_ensure_measured_weight", no_measure)
    monkeypatch.setattr(llm_lifecycle, "_resolve_dflash_drafter", no_drafter)
    monkeypatch.setattr(pods.llm_pod_manager, "ensure_pod", ensure_pod)

    async def load_and_settle():
        result = await llm_lifecycle.load_model("Qwen/Qwen3.5-4B", backend="vllm-tkspark")
        await asyncio.sleep(0)
        return result

    result = asyncio.run(load_and_settle())
    assert result.state == ModelState.loading
    assert result.backend_id == "vllm-tkspark/qwen-qwen3-5-4b"
    assert ensured == [("vllm", "tkspark", "Qwen/Qwen3.5-4B")]


def test_a_load_waits_for_a_model_starting_on_the_node(world, monkeypatch):
    """Engines on a node start one at a time: a load beside a loading model is refused."""
    import app.services.llm_model_registry as reg

    other = entry(id="Qwen/Qwen3-8B", state=ModelState.loading, backend_id="vllm-tkspark/qwen-qwen3-8b")
    mine = entry(id="Qwen/Qwen3.5-4B")
    models = {"Qwen/Qwen3-8B": other, "Qwen/Qwen3.5-4B": mine}
    monkeypatch.setattr(reg, "llm_model_registry", SimpleNamespace(
        get_model=lambda mid: models.get(mid), list_models=lambda: list(models.values()),
        update_model_state=lambda *a, **k: None))
    monkeypatch.setattr(llm_lifecycle, "_load_performance", type(llm_lifecycle)._load_performance.__get__(llm_lifecycle))

    result = asyncio.run(llm_lifecycle.load_model("Qwen/Qwen3.5-4B", backend="vllm-tkspark"))
    assert result.state == ModelState.deployable
    assert "Qwen/Qwen3-8B" in result.message


def test_a_model_on_no_installed_backend_type_is_refused_with_the_installed_ones(world, monkeypatch):
    world.model.server_type = ["flare"]
    result = asyncio.run(llm_lifecycle.load_model("Qwen/Qwen3-8B", node="tkspark"))
    assert result.state == ModelState.deployable
    assert "flare" in result.message and "vllm" in result.message
    assert world.captured == {}


def test_a_backend_the_model_does_not_run_on_is_refused(world):
    result = asyncio.run(llm_lifecycle.load_model("Qwen/Qwen3-8B", backend="ollama-tkamd2"))
    assert result.state == ModelState.deployable
    assert "does not run on ollama" in result.message
    assert world.captured == {}


def test_without_a_backend_the_requested_tier_picks_the_type(world):
    world.model.server_type = ["vllm", "ollama"]
    from app.api.llm.schemas import ModelTier

    asyncio.run(llm_lifecycle.load_model("Qwen/Qwen3-8B", node="tkamd2", tier=ModelTier.flexible))
    assert world.captured["backend"] == "ollama"
    world.captured.clear()
    asyncio.run(llm_lifecycle.load_model("Qwen/Qwen3-8B", node="tkamd2"))
    assert world.captured["backend"] == "vllm"


@pytest.fixture
def flare_installed(llm_backend_types_installed):
    from app.services.llm_backend_types import BackendType

    vllm = llm_backend_types_installed["vllm"]
    llm_backend_types_installed["flare"] = BackendType(**{
        **vllm.__dict__, "type": "flare", "display_name": "Flare", "namespace": "flare",
        "deployment": "flare-inference", "gpu_compute_capabilities": ("12.0", "12.1"),
    })


def test_a_node_whose_gpu_the_backend_does_not_run_on_is_refused(world, flare_installed):
    world.model.server_type = ["flare"]
    result = asyncio.run(llm_lifecycle.load_model("Qwen/Qwen3-8B", node="tkamd2"))
    assert result.state == ModelState.deployable
    assert "12.0, 12.1" in result.message and "8.6" in result.message
    assert world.captured == {}


def test_without_a_node_only_nodes_the_backend_runs_on_are_picked(world, flare_installed):
    world.model.server_type = ["flare"]
    world.state["nodes"] = [node("tkamd2", 90.0), node("tkspark", 66.0, cc="12.1")]
    asyncio.run(llm_lifecycle.load_model("Qwen/Qwen3-8B"))
    assert world.captured["node"] == "tkspark"


def test_without_a_node_nvfp4_weights_go_to_a_blackwell_gpu(world):
    world.model.quantization = "NVFP4"
    world.state["nodes"] = [node("tkamd2", 90.0), node("tkspark", 66.0, cc="12.1")]
    asyncio.run(llm_lifecycle.load_model("Qwen/Qwen3-8B"))
    assert world.captured["node"] == "tkspark"


def test_nvfp4_weights_on_a_gpu_older_than_blackwell_are_refused(world):
    world.model.quantization = "NVFP4"
    response = asyncio.run(llm_lifecycle.load_model("Qwen/Qwen3-8B", backend="vllm", node="tkamd2"))
    assert "NVFP4 weights are computed by GPUs of compute capability 10.0 or higher" in response.message
    assert "tkamd2 has 8.6" in response.message and "node" not in world.captured


def test_weights_run_on():
    assert lifecycle_module.weights_run_on("BF16", "8.6")
    assert lifecycle_module.weights_run_on("NVFP4", "12.1") and lifecycle_module.weights_run_on("NVFP4", "10.0")
    assert not lifecycle_module.weights_run_on("NVFP4", "8.9")
    assert not lifecycle_module.weights_run_on("NVFP4", None)


def test_a_node_the_backend_deployment_excludes_is_refused(world):
    world.state["excluded"].add("tkspark")
    out = asyncio.run(llm_lifecycle.load_model("Qwen/Qwen3-8B", backend="vllm", node="tkspark"))
    assert "cannot run on tkspark" in out.message
    assert "node" not in world.captured


def test_without_a_node_an_excluded_node_is_not_picked(world):
    world.state["excluded"].add("tkspark")
    asyncio.run(llm_lifecycle.load_model("Qwen/Qwen3-8B", backend="vllm"))
    assert world.captured["node"] == "tkamd2"
