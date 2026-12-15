# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: MIT

import logging

from fastapi import APIRouter, HTTPException

from app.api.llm.schemas import (
    LoadOptionBackend,
    LoadOptionsResponse,
    ModelLoadRequest,
    ModelLoadResponse,
    ModelUnloadRequest,
)
from app.services.llm_lifecycle import LoadOverrides, llm_lifecycle
from app.services.llm_model_registry import llm_model_registry

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get(
    "/{model_id:path}/load-options",
    response_model=LoadOptionsResponse,
    operation_id="llm_get_load_options",
)
async def get_load_options(model_id: str):
    """What a load of this model can use: the GPU nodes and the memory it needs.

    gpu_nodes is every GPU node with its ai_remaining_gb, available_slots and
    the models allocated on it; a node fits when ai_remaining_gb covers
    estimated_memory_gb (the estimate is for the default context, the largest
    of 32768, 16384 and 8192 the model allows) and a slot is free.

    compatible_backends lists only the backend pods running now whose type the
    model supports. It is not the list of nodes that can serve the model: the
    pod of a per-model-pod backend (llm_list_backend_types) is created on the
    chosen node by the load itself, so a node without a pod is a valid target. Each such pod
    serves one model, and each model loaded on a node gets its own pod, so
    several can share a node while ai_remaining_gb and a free slot allow.
    """
    from app.services.llm_backend_discovery import llm_backend_discovery
    from app.services.llm_gpu_tracker import llm_gpu_tracker

    entry = llm_model_registry.get_model(model_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"Model '{model_id}' not found")

    backends = []
    for b in llm_backend_discovery.list_backends():
        if b.type in (entry.server_type or []):
            backends.append(LoadOptionBackend(
                id=b.id,
                name=b.name,
                type=b.type,
                status=b.status,
                node=b.node,
            ))

    gpu_status = await llm_gpu_tracker.get_status()
    gpu_nodes = gpu_status.nodes

    # The estimate is for the largest context a load defaults to; the load
    # itself steps down when the chosen node has less memory.
    default_context = min(llm_lifecycle.CONTEXT_CHOICES[0], entry.context_length or llm_lifecycle.CONTEXT_CHOICES[0])
    estimated_memory = llm_lifecycle._estimate_memory(entry, default_context)

    return LoadOptionsResponse(
        model_id=model_id,
        compatible_backends=backends,
        gpu_nodes=gpu_nodes,
        estimated_memory_gb=estimated_memory,
        context_length=entry.context_length,
    )


@router.post(
    "/{model_id:path}/load",
    response_model=ModelLoadResponse,
    operation_id="llm_load_model",
)
async def load_model(model_id: str, request: ModelLoadRequest = ModelLoadRequest()):
    """Load a mirrored model on a GPU node; answers at once, the load runs on.

    node names the target; without it the node with the most AI memory left
    takes the model. backend is an installed backend type
    (llm_list_backend_types, such as vllm) or a type on a node such as
    vllm-tkspark, which also names the node. max_context_length defaults to the largest of 32768, 16384 and
    8192 that the model allows and the node has memory for. gpus, for a backend whose pod serves one model
    (vLLM, TensorRT-LLM): the GPUs of the node the pod takes, such as 1 to try a model on one card of a node
    with two; on a node of discrete GPUs the memory estimate then does not refuse the load, and the engine
    fails by itself if the model does not fit (the state turns "deployable" with last_error). gpus, for the
    heads backend, whose pod serves several models: the GPUs the node's pod takes when this load starts it,
    each holding a copy of every model loaded on the pod, so that requests are answered on all of them at
    once (1 when not given); a pod that runs already keeps its GPUs, and a load asking for others is refused.

    A node whose taints the backend's pods do not tolerate refuses the load at once.

    Levers, for a model the gateway's memory plan sizes wrongly; each replaces one figure of the plan for this
    load only, on a backend whose pod serves one model (vLLM, SGLang, llama.cpp, TensorRT-LLM, ...):
    memory_gb, the GiB the load takes: its booking on the node, its Scheduler hold and its GPU memory limit (the
    engine's share is then not booked on top of it). gpu_memory_utilization, the share of the GPU's memory
    given to an engine that takes one (vLLM, SGLang); on unified memory (the GB10) vLLM counts the memory other
    processes use on the node as its own, so its share covers that memory too. pod_memory_gb, the pod's memory
    limit. gpu_limit false, the pod runs without its hold's GPU memory limit. extra_server_args, engine
    arguments added after the catalogue's (such as ["--kv-cache-memory-bytes", "20G"]). The load still fits
    within the node's AI budget and the namespace quota.

    The answer is HTTP 200 whether the load was accepted or refused: state
    "loading" with a backend_id means accepted, any other state means refused
    and message says why (already loaded, does not fit the node's remaining
    memory, backend disabled). Several vLLM, TensorRT-LLM or embeddings models
    can share a node, each in its own pod; they start one at a time, so a
    load on a node where another model is loading is refused. Follow
    the load with llm_get_model_status until the state is "available", or
    "deployable" with last_error when it failed.
    """
    entry = llm_model_registry.get_model(model_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"Model '{model_id}' not found")

    result = await llm_lifecycle.load_model(
        model_id,
        tier=request.tier,
        keep_alive=request.keep_alive,
        backend=request.backend,
        node=request.node,
        max_context_length=request.max_context_length,
        num_speculative_tokens=request.num_speculative_tokens,
        gpus=request.gpus,
        overrides=LoadOverrides(
            memory_gb=request.memory_gb,
            gpu_memory_utilization=request.gpu_memory_utilization,
            pod_memory_gb=request.pod_memory_gb,
            gpu_limit=request.gpu_limit,
            extra_server_args=request.extra_server_args,
        ),
    )
    return result


@router.post(
    "/{model_id:path}/unload",
    response_model=ModelLoadResponse,
    operation_id="llm_unload_model",
)
async def unload_model(model_id: str, request: ModelUnloadRequest = ModelUnloadRequest()):
    """Unload a served model and free its GPU memory.

    A model in state "available" is unloaded. A model in state "loading" into
    its own pod (vLLM, TensorRT-LLM) has its load cancelled: its Deployment is
    deleted, whether its pod runs or waits to be scheduled, and the model is
    deployable again. The answer's message names the state otherwise. The last model on a pod takes the pod down
    with it; a per-model-pod backend's pod holds one model. Other users may be calling
    the model: unload only what you loaded or what the user asked to stop.
    """
    entry = llm_model_registry.get_model(model_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"Model '{model_id}' not found")

    result = await llm_lifecycle.unload_model(model_id, request.force)
    return result
