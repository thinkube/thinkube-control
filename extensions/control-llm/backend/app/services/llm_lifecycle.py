# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: MIT

import asyncio
import logging
import os
from typing import Optional

import json as json_mod
from dataclasses import dataclass
from typing import List

import httpx

from app.api.llm.schemas import ModelLoadResponse, ModelState, ModelTier, model_id_to_ollama_name
from app.services.llm_backend_types import DRIVER_OLLAMA, DRIVER_SHARED_POD, SHARED_POD_ADMIN, llm_backend_types
from app.services import gpu_holds
from app.services.llm_pod_manager import GpuLimitError, model_slug
from app.core.config import settings

# The share of its pod's GPU memory limit a server that takes a share (gpu_memory_share) is given; the rest of the
# limit holds the CUDA context and the other memory the server does not count in its share
LIMITED_SHARE = 0.9

logger = logging.getLogger(__name__)

MLFLOW_ARTIFACT_BASE = "/mlflow-models/artifacts"


def parse_backend_id(backend_id: str) -> tuple[str, Optional[str]]:
    """Parse a backend id into (backend_type, node_name).

    Ids are 'backend_type-node_name' for a shared backend (Ollama), which
    hosts many models per node, and 'backend_type-node_name/model' for
    one-model backends. Types and node names both contain hyphens, so the
    type is matched against the installed backend types, longest first.
    An id of no installed type is returned whole, with no node.
    """
    if not backend_id:
        return backend_id, None
    backend_id = backend_id.split("/", 1)[0]
    for prefix in sorted(llm_backend_types.names(), key=len, reverse=True):
        if backend_id == prefix:
            return prefix, None
        if backend_id.startswith(prefix + "-"):
            node = backend_id[len(prefix) + 1:]
            return prefix, node if node else None
    return backend_id, None


def is_shared_backend_id(backend_id: str) -> bool:
    """Whether the backend id names a pod that hosts many models."""
    backend = llm_backend_types.get(parse_backend_id(backend_id or "")[0])
    return backend is not None and backend.shared



# NVFP4 weights are computed by Blackwell tensor cores: compute capability 10.0 and higher
NVFP4_MIN_CAPABILITY = (10, 0)


def weights_run_on(quantization: Optional[str], compute_capability: Optional[str]) -> bool:
    """Whether a GPU of this compute capability ("major.minor") computes weights of this quantization."""
    if "NVFP4" not in (quantization or "").upper():
        return True
    if not compute_capability:
        return False
    major, minor = (int(part) for part in compute_capability.split(".", 1))
    return (major, minor) >= NVFP4_MIN_CAPABILITY


# Share of a 16-bit checkpoint's size that its weights take in GPU memory when
# vLLM quantizes them while loading (`--quantization <method>` in the model's
# server_args). FP8 stores one byte per weight instead of two.
ONLINE_QUANTIZATION_SHARE = {"fp8": 0.5}
SIXTEEN_BIT = ("BF16", "FP16", "F16")


def online_quantization(server_args: Optional[list[str]]) -> Optional[str]:
    """The method of `--quantization` in vLLM server arguments, or None."""
    args = server_args or []
    for i, arg in enumerate(args):
        if arg.startswith("--quantization="):
            return arg.split("=", 1)[1]
        if arg == "--quantization":
            if i + 1 == len(args):
                raise ValueError("server_args end with --quantization and no method")
            return args[i + 1]
    return None


def served_weight_share(entry) -> float:
    """Share of the checkpoint's weight size that the served weights take."""
    method = online_quantization(getattr(entry, "server_args", None))
    if method is None:
        return 1.0
    if method not in ONLINE_QUANTIZATION_SHARE:
        raise ValueError(
            f"{entry.id}: server_args quantize with '{method}', and the memory plan "
            f"knows only {sorted(ONLINE_QUANTIZATION_SHARE)}"
        )
    if (entry.quantization or "").upper() not in SIXTEEN_BIT:
        raise ValueError(
            f"{entry.id}: server_args quantize to {method} while loading, which needs a "
            f"16-bit checkpoint; the catalog says {entry.quantization}"
        )
    return ONLINE_QUANTIZATION_SHARE[method]


@dataclass(frozen=True)
class LoadOverrides:
    """A load's replacements of the gateway's memory plan, each for one figure of it (ModelLoadRequest)."""
    memory_gb: Optional[float] = None
    gpu_memory_utilization: Optional[float] = None
    pod_memory_gb: Optional[int] = None
    gpu_limit: bool = True
    extra_server_args: Optional[List[str]] = None

    def any(self) -> bool:
        return (self.memory_gb is not None or self.gpu_memory_utilization is not None
                or self.pod_memory_gb is not None or not self.gpu_limit or bool(self.extra_server_args))


class LLMLifecycleManager:
    def __init__(self):
        self._load_timeout = int(os.getenv("LLM_MODEL_LOAD_TIMEOUT_SECONDS", "300"))
        self._loading_locks: dict[str, asyncio.Event] = {}
        # Node memory planned for each calibrated model at its last load, in GiB.
        self._planned_gb: dict[str, float] = {}
        # The models whose load waits for the Scheduler to give its pod GPUs; the pod's Deployment is made
        # once it has them
        self._awaiting_gpus: set[str] = set()

    def awaits_gpus(self, model_id: str) -> bool:
        """Whether a load of the model waits for its pod's GPUs: it is loading and has no Deployment yet."""
        return model_id in self._awaiting_gpus

    # Default serving context when the caller doesn't specify one. Keeps every
    # caller (UI and MCP/API) consistent and avoids deploying at the model's full
    # window (e.g. 256K), which wastes KV-cache memory. Matches the frontend
    # LoadModelDialog DEFAULT_CONTEXT (8192). Capped at the model's real context.
    DEFAULT_CONTEXT_LENGTH = 8192

    async def load_model(
        self,
        model_id: str,
        tier: Optional[ModelTier] = None,
        keep_alive: Optional[str] = None,
        backend: Optional[str] = None,
        node: Optional[str] = None,
        max_context_length: Optional[int] = None,
        num_speculative_tokens: Optional[int] = None,
        gpus: Optional[int] = None,
        overrides: LoadOverrides = LoadOverrides(),
    ) -> ModelLoadResponse:
        from app.services.llm_model_registry import llm_model_registry
        from app.services.llm_gpu_tracker import llm_gpu_tracker

        entry = llm_model_registry.get_model(model_id)
        if entry is None:
            return ModelLoadResponse(
                model_id=model_id, state=ModelState.registered, message=f"Model '{model_id}' not found"
            )

        # Auxiliary models (e.g. DFlash drafters) only run inside a target model's
        # vLLM via --speculative-config; they are never loaded standalone.
        if entry.role != "primary":
            return ModelLoadResponse(
                model_id=model_id, state=entry.state,
                message=f"Model '{model_id}' is an auxiliary {entry.role} model and cannot be loaded standalone"
            )

        installed = [t for t in entry.server_type if llm_backend_types.get(t) is not None]
        if not installed:
            return ModelLoadResponse(
                model_id=model_id, state=entry.state,
                message=(
                    f"None of the model's backend types ({', '.join(entry.server_type) or 'none'}) "
                    f"is installed; installed: {', '.join(llm_backend_types.names()) or 'none'}"
                ),
            )

        if entry.state == ModelState.available:
            return ModelLoadResponse(
                model_id=model_id, state=ModelState.available,
                message="Model is already loaded", backend_id=entry.backend_id
            )

        if entry.state == ModelState.loading:
            return ModelLoadResponse(
                model_id=model_id, state=ModelState.loading, message="Model is already loading"
            )

        # `backend` may be a backend type (vllm, ollama, ...) or the id of a
        # discovered backend (vllm-tkspark, ollama-tkamd2), which also names
        # its node. Anything else is refused with the forms that are accepted.
        resolved_backend, backend_node, refusal = self._resolve_backend_arg(backend)
        if refusal:
            return ModelLoadResponse(model_id=model_id, state=entry.state, message=refusal)
        node = node or backend_node

        # Without a backend, the model's first installed backend type of the
        # requested tier; with no tier, performance when the model has one.
        if not resolved_backend:
            resolved_tier = tier or (
                ModelTier.performance
                if any(llm_backend_types.require(t).performance for t in installed)
                else ModelTier.flexible
            )
            resolved_backend = next(
                (t for t in installed if llm_backend_types.require(t).tier == resolved_tier.value),
                installed[0],
            )

        if resolved_backend not in entry.server_type:
            return ModelLoadResponse(
                model_id=model_id, state=entry.state,
                message=(
                    f"Model '{model_id}' does not run on {resolved_backend}; "
                    f"its backend types are {', '.join(entry.server_type)}"
                ),
            )
        backend_type = llm_backend_types.require(resolved_backend)

        # Without a node, the GPU node with the most AI memory left whose GPU
        # the backend runs on takes it.
        if not node:
            node = await self._pick_node(backend_type, entry)
            if not node:
                return ModelLoadResponse(
                    model_id=model_id, state=entry.state,
                    message=f"No GPU node is known that {backend_type.display_name} runs {model_id} on; a target node is required",
                )
        refusal = self._gpu_refusal(backend_type, node, entry)
        if refusal:
            return ModelLoadResponse(model_id=model_id, state=entry.state, message=refusal)
        from app.services.llm_pod_manager import llm_pod_manager
        refusal = await asyncio.to_thread(llm_pod_manager.node_refusal, backend_type.type, node)
        if refusal:
            return ModelLoadResponse(model_id=model_id, state=entry.state, message=refusal)

        # The serving context when the caller does not say: the largest of
        # 32k, 16k, 8k that the model allows and the node has memory for.
        if max_context_length is None:
            max_context_length = await self._default_context(
                entry, node, backend_type.gpu_memory_share, backend_type.host_cache_gib, backend_type.type
            )

        driver = backend_type.driver
        if gpus is not None and driver == DRIVER_OLLAMA:
            return ModelLoadResponse(
                model_id=model_id, state=entry.state,
                message=(f"gpus places a model whose pod serves it alone, or the GPUs of a pod that holds a copy "
                         f"of its models on each; {backend_type.display_name} serves many models in one server"),
            )
        if overrides.any() and driver in (DRIVER_SHARED_POD, DRIVER_OLLAMA):
            return ModelLoadResponse(
                model_id=model_id, state=entry.state,
                message=(f"memory_gb, gpu_memory_utilization, pod_memory_gb, gpu_limit and extra_server_args set a "
                         f"pod that serves one model; {backend_type.display_name} serves several models in one pod"),
            )
        if driver == DRIVER_SHARED_POD:
            return await self._load_shared(model_id, resolved_backend, node, gpus)
        if driver == DRIVER_OLLAMA:
            return await self._load_ollama(model_id, resolved_backend, keep_alive, node, max_context_length=max_context_length)
        return await self._load_performance(model_id, backend=resolved_backend, node=node, max_context_length=max_context_length, num_speculative_tokens=num_speculative_tokens, gpus=gpus, overrides=overrides)

    CONTEXT_CHOICES = (32768, 16384, 8192)

    def _resolve_backend_arg(self, backend: Optional[str]):
        """``(backend_type, node, refusal)`` for the caller's ``backend`` argument."""
        from app.services.llm_backend_discovery import llm_backend_discovery
        from app.services.llm_gpu_tracker import llm_gpu_tracker

        if not backend:
            return None, None, None
        types = llm_backend_types.names()
        if backend in types:
            return backend, None, None
        # '<type>-<node>' names a backend type on a GPU node; the load creates
        # the pod there, so no pod has to be running. A full backend id
        # ('vllm-tkspark/<model>') names the same type and node.
        backend_type, node = parse_backend_id(backend)
        if backend_type in types and node and llm_gpu_tracker.get_node(node) is not None:
            return backend_type, node, None
        found = llm_backend_discovery.get_backend(backend)
        if found is not None:
            return found.type, found.node, None
        forms = sorted({f"{t}-{n}" for t in types for n in llm_gpu_tracker.node_names()})
        return None, None, (
            f"backend '{backend}' is neither an installed backend type ({', '.join(types) or 'none'}) "
            f"nor a backend type on a GPU node ({', '.join(forms) or 'no GPU nodes known yet'})"
        )

    def _gpu_refusal(self, backend_type, node: str, entry) -> Optional[str]:
        """Why the backend, or the model's weights, cannot run on the node's GPU, or None when they can."""
        from app.services.llm_gpu_tracker import llm_gpu_tracker

        found = llm_gpu_tracker.get_node(node)
        if found is None:
            return None
        if not backend_type.runs_on(found.compute_capability):
            return (
                f"{backend_type.display_name} runs on GPUs of compute capability "
                f"{', '.join(backend_type.gpu_compute_capabilities)}; {node} has "
                f"{found.compute_capability or 'an unknown one'} ({found.gpu_product or 'GPU'})"
            )
        if not weights_run_on(entry.quantization, found.compute_capability):
            return (
                f"{entry.quantization} weights are computed by GPUs of compute capability "
                f"{NVFP4_MIN_CAPABILITY[0]}.{NVFP4_MIN_CAPABILITY[1]} or higher (Blackwell); {node} has "
                f"{found.compute_capability or 'an unknown one'} ({found.gpu_product or 'GPU'})"
            )
        return None

    async def _pick_node(self, backend_type, entry) -> Optional[str]:
        """The GPU node, among those the backend's pods can be scheduled on and the backend and the model's weights
        run on, with the most AI memory left and a free slot, else the most memory."""
        from app.services.llm_gpu_tracker import llm_gpu_tracker
        from app.services.llm_pod_manager import llm_pod_manager

        status = await llm_gpu_tracker.get_status()
        nodes = [n for n in status.nodes
                 if backend_type.runs_on(n.compute_capability) and weights_run_on(entry.quantization, n.compute_capability)
                 and await asyncio.to_thread(llm_pod_manager.node_refusal, backend_type.type, n.name) is None]
        if not nodes:
            return None
        free = [n for n in nodes if n.available_slots > 0]
        best = max(free or nodes, key=lambda n: n.ai_remaining_gb)
        return best.name

    async def _default_context(
        self, entry, node: str, takes_share: bool = False, host_cache_gb: int = 0, backend_type: Optional[str] = None,
    ) -> int:
        """The largest of CONTEXT_CHOICES the model allows and the node has memory for."""
        from app.services.llm_gpu_tracker import llm_gpu_tracker

        cap = entry.context_length or self.CONTEXT_CHOICES[0]
        choices = [c for c in self.CONTEXT_CHOICES if c <= cap] or [min(cap, self.CONTEXT_CHOICES[-1])]
        weight = self._weight_gb(entry) or 0.0
        for context in choices:
            share, estimated = self._memory_plan(entry, context, node, backend_type)
            if llm_gpu_tracker.is_uma(node):
                estimated += host_cache_gb
            sizing = await llm_gpu_tracker.plan_sizing(
                node, estimated, self._gpus_needed(estimated, node), weight_gb=weight,
                share_gb=share, takes_share=takes_share, host_cache_gb=host_cache_gb,
            )
            if sizing.get("fits"):
                return context
        return choices[-1]

    def _calibrated_memory(self, entry, context: int, node: str) -> Optional[tuple[float, float]]:
        """``(vLLM share, node memory)`` in GiB from the model's calibration.

        The calibration (models.json, written by thinkube-metadata's
        scripts/calibrate_models.py) holds, per memory type, what vLLM measured
        when the model ran alone: weights, KV cache bytes per token, the
        overhead inside its memory share, and the node memory the load took.
        The share is weights + overhead + context x KV bytes per token. On
        unified memory the process's memory outside the share comes from the
        same pool, so the node needs that too. None when the model has no
        calibration for the node's memory type.
        """
        from app.services.llm_gpu_tracker import llm_gpu_tracker

        memory_type = llm_gpu_tracker.memory_type(node)
        cal = (entry.calibration or {}).get(memory_type)
        if not cal:
            return None
        gib = 1024 ** 3
        fixed = cal["weight_bytes"] + cal["overhead_bytes"]
        share = fixed + context * cal["kv_bytes_per_token"]
        node_bytes = share
        if memory_type == "uma":
            measured_share = fixed + cal["measured_with"]["kv_tokens"] * cal["kv_bytes_per_token"]
            node_bytes += cal["node_delta_bytes"] - measured_share
        return round(share / gib, 2), round(node_bytes / gib, 2)

    def _memory_plan(
        self, entry, context: Optional[int], node: str, backend_type: Optional[str] = None,
    ) -> tuple[Optional[float], float]:
        """``(vLLM share or None, node memory)`` in GiB for a load of the model.

        Calibrated models are sized from their calibration; a model without
        one for the node's memory type, from the estimate from its size, or
        from what it took when it was served with this setting before when
        that is more. A measurement never lowers the estimate: a server that
        loads its model at its first request was measured idle, and the GPU
        memory limit refuses the pod memory past its booking.
        """
        calibrated = self._calibrated_memory(entry, context, node) if context else None
        if calibrated:
            return calibrated
        estimated = self._estimate_memory(entry, context)
        measured = self._measured(entry, backend_type, node, context) if context and backend_type else None
        if measured:
            from app.services.llm_gpu_tracker import llm_gpu_tracker

            return None, max(estimated, measured.node_gb(llm_gpu_tracker.memory_type(node)))
        return None, estimated

    @staticmethod
    def _measured(entry, backend_type: str, node: str, context: int):
        """What the model took when it was served with this backend type and context on a node of this memory
        type (llm_memory_record), or None."""
        from app.services.llm_gpu_tracker import llm_gpu_tracker
        from app.services.llm_memory_record import memory_record

        return memory_record.measured(entry.id, backend_type, llm_gpu_tracker.memory_type(node), context)

    def planned_memory_gb(self, model_id: str) -> Optional[float]:
        """The node memory planned for the model's last load by this gateway process."""
        return self._planned_gb.get(model_id)

    def booked_memory_gb(
        self, entry, context: int, node: str, engine_gb: Optional[float] = None, backend_type: Optional[str] = None,
    ) -> float:
        """The node memory to book for a model a pod serves with this context, as its load plans it: the
        calibrated figure and its margin, else the estimate, with the server's host cache on unified memory; or,
        for a server that takes a share of the GPU's memory (engine_gb, the share over all its GPUs), that share
        when it is larger."""
        from app.services.llm_gpu_tracker import CALIBRATED_MARGIN_GB

        calibrated = self._calibrated_memory(entry, context, node)
        if calibrated:
            planned = round(calibrated[1] + CALIBRATED_MARGIN_GB, 2)
        else:
            planned = self._memory_plan(entry, context, node, backend_type)[1]
        if backend_type:
            planned += self._node_host_cache_gb(backend_type, node)
        return round(max(planned, engine_gb or 0.0), 2)

    @staticmethod
    def _node_host_cache_gb(backend_type: str, node: str) -> int:
        """The server's host cache (host_cache_gib) where it is node memory the GPU shares: on unified memory."""
        from app.services.llm_gpu_tracker import llm_gpu_tracker

        if not llm_gpu_tracker.is_uma(node):
            return 0
        return llm_backend_types.require(backend_type).host_cache_gib

    def _gpus_needed(self, estimated_memory_gb: float, node_name: str) -> int:
        import math
        from app.services.llm_gpu_tracker import llm_gpu_tracker

        if llm_gpu_tracker.is_uma(node_name):
            return 1
        node = llm_gpu_tracker.get_node(node_name)
        if not node:
            return 1
        per_gpu = node.per_gpu_memory_gb
        if per_gpu <= 0:
            return 1
        return math.ceil(estimated_memory_gb / (per_gpu * llm_gpu_tracker._memory_threshold))

    async def _load_ollama(
        self, model_id: str, backend_type: str, keep_alive: Optional[str] = None,
        node: Optional[str] = None, max_context_length: Optional[int] = None,
    ) -> ModelLoadResponse:
        from app.services.llm_model_registry import llm_model_registry

        if not node:
            return ModelLoadResponse(
                model_id=model_id, state=ModelState.deployable,
                message="A target node is required to load a model"
            )

        entry = llm_model_registry.get_model(model_id)
        estimated_memory = self._estimate_memory(entry, max_context_length)

        backend_id = f"{backend_type}-{node}"
        llm_model_registry.update_model_state(model_id, ModelState.loading, backend_id)

        asyncio.create_task(
            self._load_ollama_background(
                model_id, backend_type, keep_alive, node, backend_id, estimated_memory,
                max_context_length,
            )
        )

        return ModelLoadResponse(
            model_id=model_id, state=ModelState.loading,
            message="Loading model — this may take several minutes", backend_id=backend_id
        )

    async def _load_ollama_background(
        self, model_id: str, backend_type: str, keep_alive: Optional[str],
        target_node: Optional[str], backend_id: str, estimated_memory: float,
        max_context_length: Optional[int] = None,
    ):
        from app.services.llm_model_registry import llm_model_registry
        from app.services.llm_gpu_tracker import llm_gpu_tracker
        from app.services.llm_ollama_client import ollama_client
        from app.services.llm_pod_manager import llm_pod_manager

        event = asyncio.Event()
        self._loading_locks[model_id] = event

        try:
            gpu_count = self._gpus_needed(estimated_memory, target_node)
            # The pod's GPUs are the Scheduler's to give, and to refuse when they do not hold this model too
            from app.services import gpu_holds

            self._awaiting_gpus.add(model_id)
            try:
                try:
                    pod_gpus = await self._shared_pod_gpus(backend_type, target_node, gpu_count, estimated_memory)
                except gpu_holds.HoldError as e:
                    llm_model_registry.update_model_state(model_id, ModelState.deployable, error=str(e))
                    return
                success, managed_pod = await llm_pod_manager.ensure_pod(backend_type, target_node,
                                                                        gpu_count=gpu_count, wait_ready=False,
                                                                        **pod_gpus)
            finally:
                self._awaiting_gpus.discard(model_id)
            if success:
                success, managed_pod = await llm_pod_manager.ensure_pod(backend_type, target_node,
                                                                        gpu_count=gpu_count)
            if not success or managed_pod is None:
                if pod_gpus:
                    await gpu_holds.end(pod_gpus["hold_id"])
                llm_model_registry.update_model_state(
                    model_id, ModelState.deployable,
                    error=f"Failed to start Ollama pod on {target_node}",
                )
                logger.error(f"Failed to start Ollama pod on {target_node}")
                return
            try:
                await self.keep_shared_pod_limit(backend_type, target_node)
            except (gpu_holds.HoldError, GpuLimitError) as e:
                llm_model_registry.update_model_state(model_id, ModelState.deployable, error=str(e))
                return
            # The pod is known now; discovery registers it only on its next pass.
            port = llm_backend_types.require(backend_type).port
            ollama_client.register_node(
                target_node, f"http://{managed_pod.pod_ip}:{port}",
                managed_pod.pod_name, managed_pod.namespace,
            )

            if not await ollama_client.is_available(target_node):
                llm_model_registry.update_model_state(
                    model_id, ModelState.deployable,
                    error=f"Ollama pod on {target_node} is not responding",
                )
                logger.error(f"Ollama pod on {target_node} is not responding")
                return

            can_load, reason = await llm_gpu_tracker.check_can_load(
                estimated_memory, node_name=target_node
            )
            if not can_load:
                candidate = self._select_eviction_candidate(target_node=target_node)
                if candidate:
                    logger.info(f"Evicting {candidate} to make room for {model_id}")
                    await self.unload_model(candidate)
                    can_load, reason = await llm_gpu_tracker.check_can_load(
                        estimated_memory, node_name=target_node
                    )
                if not can_load:
                    llm_model_registry.update_model_state(
                        model_id, ModelState.deployable,
                        error=f"Insufficient GPU resources: {reason}",
                    )
                    logger.error(f"Insufficient GPU resources for {model_id}: {reason}")
                    return

            entry = llm_model_registry.get_model(model_id)
            catalog_serving = entry.serving_name if entry else None

            models = await ollama_client.list_models(node=target_node)
            model_names = [m.get("name", "") for m in models]
            ollama_name = self._find_ollama_name(model_id, model_names)
            if not ollama_name and catalog_serving:
                ollama_name = self._find_ollama_name(catalog_serving, model_names)

            load_error = None
            if ollama_name:
                success, load_error = await ollama_client.load_model(ollama_name, keep_alive, node=target_node, max_context_length=max_context_length)
            else:
                gguf_path = await self._resolve_gguf_path(model_id)
                if not gguf_path:
                    llm_model_registry.update_model_state(
                        model_id, ModelState.deployable,
                        error=f"GGUF artifact not found for '{model_id}' in MLflow",
                    )
                    logger.error(f"Could not find GGUF artifact for '{model_id}' in MLflow")
                    return

                ollama_name = catalog_serving or model_id_to_ollama_name(model_id)
                logger.info(f"Creating Ollama model '{ollama_name}' from {gguf_path}")
                success = await ollama_client.create_model(
                    ollama_name, gguf_path, node=target_node,
                    reasoning_format=entry.reasoning_format if entry else None,
                    stop_tokens=entry.stop_tokens if entry else None,
                )
                if success:
                    llm_model_registry.register_ollama_alias(ollama_name, model_id)
                    success, load_error = await ollama_client.load_model(ollama_name, keep_alive, node=target_node, max_context_length=max_context_length)
                else:
                    success = False
                    load_error = f"Failed to create Ollama model from GGUF"

            if success:
                llm_model_registry.update_model_state(model_id, ModelState.available, backend_id)
                llm_gpu_tracker.record_allocation(
                    model_id, backend_id, estimated_memory, node_name=target_node
                )
                logger.info(f"Model '{model_id}' loaded successfully on {backend_id}")
            else:
                llm_model_registry.update_model_state(
                    model_id, ModelState.deployable, error=load_error,
                )
                logger.error(f"Failed to load model '{model_id}' on Ollama: {load_error}")
        except Exception as e:
            logger.error(f"Background load failed for {model_id}: {e}")
            llm_model_registry.update_model_state(
                model_id, ModelState.deployable, error=str(e),
            )
        finally:
            event.set()
            self._loading_locks.pop(model_id, None)

    # A shared pod loads a model as it holds it: reading its files from MLflow, and its base when it is the first
    # model on that base
    SHARED_LOAD_TIMEOUT = 900

    def _shared_memory(self, entry, node: str) -> float:
        """A model's memory on a node's shared pod: its own weights and 1 GiB for its work, and its base's weights
        when no model on the same base is on the node yet (the pod holds a base once): the bytes the part's entry
        gives for its base as it is held (base_weight_bytes), else the base's own weights, and the bytes its engine
        takes besides them (base_engine_bytes: the vllm engine's cache and work)."""
        from app.services.llm_gpu_tracker import llm_gpu_tracker
        from app.services.llm_model_registry import llm_model_registry

        own = self._weight_gb(entry) or 0.0
        base_id = getattr(entry, "base_model", None)
        if base_id is None:
            return round(own + 1.0, 1)
        if any(getattr(llm_model_registry.get_model(a.model_id), "base_model", None) == base_id
               for a in llm_gpu_tracker._allocations.get(node, []) if a.model_id != entry.id):
            return round(own, 2)
        base = llm_model_registry.get_model(base_id)
        if base is None:
            raise ValueError(f"{entry.id}'s base {base_id} is not in the catalogue")
        held = getattr(entry, "base_weight_bytes", None)
        base_gb = held / (1024 ** 3) if held else (self._weight_gb(base) or 0.0)
        engine_gb = (getattr(entry, "base_engine_bytes", None) or 0) / (1024 ** 3)
        return round(base_gb + engine_gb + own + 1.0, 1)

    def booked_shared(self, entry, backend_type: str, node: str) -> tuple[float, int]:
        """(GiB, GPUs) a model on a node's shared pod that this process did not load is booked for: its memory as
        its load books it (_shared_memory: its base and engine with the first model on that base the node books),
        once on each GPU of the pod's hold; a pod without a hold asked Kubernetes for one GPU."""
        from app.services import gpu_holds
        from app.services.llm_pod_manager import llm_pod_manager

        _, hold_id = llm_pod_manager.shared_pod(backend_type, node)
        copies = gpu_holds.get_sync(hold_id)["gpus"] if hold_id else 1
        return round(self._shared_memory(entry, node) * copies, 2), copies

    def _shared_loading_memory(self, entry, node: str) -> float:
        """What loading a model on a node's shared pod reads at its peak: _shared_memory, with its base's own weights
        (its files) in place of the bytes it is held in."""
        from app.services.llm_model_registry import llm_model_registry

        if getattr(entry, "base_weight_bytes", None) is None or getattr(entry, "base_model", None) is None:
            return self._shared_memory(entry, node)
        base = llm_model_registry.get_model(entry.base_model)
        if base is None:
            raise ValueError(f"{entry.id}'s base {entry.base_model} is not in the catalogue")
        held = self._shared_memory(entry, node)
        return round(held - entry.base_weight_bytes / (1024 ** 3) + (self._weight_gb(base) or 0.0), 1) if (
            held > (self._weight_gb(entry) or 0.0) + 1.0 + 0.05) else held

    async def _shared_pod_gpus(self, backend_type: str, node: str, gpu_count: int, estimated: float) -> dict:
        """What ensure_pod needs to start a node's pod that serves several models, before one more model is
        loaded on it: the GPUs of a new hold when the pod does not run, or nothing when it runs, its hold grown
        by the model's memory first. gpu_holds.HoldError, with the Scheduler's reason, when the GPUs do not hold
        the model. A pod that runs without a hold asked Kubernetes for its GPU, and stays so until it is made
        again."""
        from app.services import gpu_holds
        from app.services.llm_gpu_tracker import llm_gpu_tracker
        from app.services.llm_pod_manager import llm_pod_manager

        runs, hold_id = await asyncio.to_thread(llm_pod_manager.shared_pod, backend_type, node)
        if runs and hold_id is None:
            return {}
        if runs:
            backend_id = f"{backend_type}-{node}"
            on_it = sum(a.estimated_memory_gb for a in llm_gpu_tracker._allocations.get(node, [])
                        if a.backend_id == backend_id)
            gpus = (await gpu_holds.get(hold_id))["gpus"]
            await gpu_holds.resize(hold_id, self._hold_memory(node, gpus, on_it + estimated)[0])
            return {}
        hold = await gpu_holds.ask(f"{backend_type}-{node}", node, gpu_count,
                                   *self._hold_memory(node, gpu_count, estimated))
        gpu_ids = await gpu_holds.granted(hold["id"])
        return {"gpu_ids": gpu_ids, "hold_id": hold["id"], "gpu_limit": await gpu_holds.gpu_limit(hold["id"])}

    async def keep_shared_pod_limit(self, backend_type: str, node: str) -> None:
        """Set the GPU memory limit of the running pod of a node that serves several models to the memory its hold
        has now: its hold grows before a model loads and shrinks after one unloads, while the limit its processes
        started with stays. Nothing for a pod without a hold, a hold of whole GPUs, or a pod started without a
        limit. gpu_holds.HoldError or GpuLimitError, with the reason, when the limit could not be set."""
        from app.services import gpu_holds
        from app.services.llm_pod_manager import llm_pod_manager

        _, hold_id = await asyncio.to_thread(llm_pod_manager.shared_pod, backend_type, node)
        if hold_id is None:
            return
        limit = await gpu_holds.gpu_limit(hold_id)
        if limit is None:
            return
        await asyncio.to_thread(llm_pod_manager.set_gpu_limit, backend_type, node, limit["set"])

    async def _shared_copies(self, backend_type: str, node: str, gpus: Optional[int]) -> int:
        """The GPUs of the node's pod that serves several models, whose server holds a copy of each model on each
        of them: the GPUs of its hold when it runs on one, else `gpus`, else 1. ValueError when `gpus` asks for
        other GPUs than the pod runs on (its models are unloaded first, and it is made again), or for more GPUs
        than the node has."""
        from app.services import gpu_holds
        from app.services.llm_gpu_tracker import llm_gpu_tracker
        from app.services.llm_pod_manager import llm_pod_manager

        runs, hold_id = await asyncio.to_thread(llm_pod_manager.shared_pod, backend_type, node)
        if runs:
            held = (await gpu_holds.get(hold_id))["gpus"] if hold_id is not None else 1
            if gpus is not None and gpus != held:
                raise ValueError(f"the {backend_type} pod on {node} runs on {held} GPU(s); unload its models for it "
                                 f"to be made again on {gpus}")
            return held
        wanted = 1 if gpus is None else gpus
        found = llm_gpu_tracker.get_node(node)
        if found is None:
            raise ValueError(f"'{node}' is not a known GPU node")
        has = found.gpu_count
        if wanted < 1 or wanted > has:
            raise ValueError(f"gpus is 1 to {has} on {node}, the GPUs it has, not {wanted}")
        return wanted

    async def _load_shared(self, model_id: str, backend_type: str, node: str,
                           gpus: Optional[int] = None) -> ModelLoadResponse:
        from app.services.llm_gpu_tracker import llm_gpu_tracker
        from app.services.llm_model_registry import llm_model_registry
        from app.services.llm_pod_manager import llm_pod_manager

        entry = llm_model_registry.get_model(model_id)
        try:
            estimated = self._shared_memory(entry, node)
        except ValueError as e:
            return ModelLoadResponse(model_id=model_id, state=entry.state, message=str(e))
        backend_id = f"{backend_type}-{node}"
        # A pod that serves no model (left by a load that failed) is made again: it takes the backend's image, the
        # GPUs and the memory limit of this load
        if not any(a.backend_id == backend_id for a in llm_gpu_tracker._allocations.get(node, [])):
            runs, _ = await asyncio.to_thread(llm_pod_manager.shared_pod, backend_type, node)
            if runs and not await llm_pod_manager.delete_pod(backend_type, node, None):
                return ModelLoadResponse(model_id=model_id, state=entry.state,
                                         message=f"The {backend_type} pod on {node} serves no model and could not "
                                                 "be deleted to be made again; see control-llm's log")
        # The pod's server holds a copy of the model on each of its GPUs, so the model takes its memory once on each
        try:
            copies = await self._shared_copies(backend_type, node, gpus)
        except ValueError as e:
            return ModelLoadResponse(model_id=model_id, state=entry.state, message=str(e))
        estimated = round(estimated * copies, 2)
        # The memory of a model on a shared pod holds its work already (_shared_memory), and the pod keeps to it (its
        # hold's GPU limit): it is checked against the whole allocatable memory, as a measured figure is
        can_load, reason = await llm_gpu_tracker.check_can_load(estimated, node_name=node, measured=True)
        if not can_load:
            return ModelLoadResponse(model_id=model_id, state=entry.state,
                                     message=f"Insufficient GPU resources on {node}: {reason}")
        # On a node whose GPU memory is the system's, the pod's memory limit holds the model, as a vLLM pod's does
        mem_limit = None
        if llm_gpu_tracker.memory_type(node) == "uma":
            # The limit holds the load too: the pod reads its base's files through the system's memory, which is the
            # GPU's there, so a base held in fewer bytes than its files (base_weight_bytes) is limited by its files
            sizing = await llm_gpu_tracker.plan_sizing(node, max(estimated, self._shared_loading_memory(entry, node)))
            if not sizing.get("fits"):
                return ModelLoadResponse(model_id=model_id, state=entry.state,
                                         message=f"Insufficient GPU resources on {node}: {sizing.get('reason')}")
            mem_limit = sizing["pod_mem_limit_gb"]
        # The pod's GPU is the Scheduler's to give, and to refuse when it does not hold this model too
        from app.services import gpu_holds

        try:
            pod_gpus = await self._shared_pod_gpus(backend_type, node, copies, estimated)
        except gpu_holds.HoldError as e:
            return ModelLoadResponse(model_id=model_id, state=entry.state, message=str(e))
        # The pod's Deployment exists before the model is marked loading: the reconcile takes a loading model
        # whose Deployment is absent for a failed load
        created, _ = await llm_pod_manager.ensure_pod(backend_type, node, gpu_count=copies, wait_ready=False,
                                                      mem_limit_gb=mem_limit, **pod_gpus)
        if not created:
            if pod_gpus:
                await gpu_holds.end(pod_gpus["hold_id"])
            return ModelLoadResponse(model_id=model_id, state=entry.state,
                                     message=f"The {backend_type} pod on {node} could not be created")
        llm_model_registry.update_model_state(model_id, ModelState.loading, backend_id)
        asyncio.create_task(self._load_shared_background(model_id, backend_type, node, backend_id, estimated,
                                                         copies))
        return ModelLoadResponse(
            model_id=model_id, state=ModelState.loading,
            message=f"Loading on the {backend_type} pod of {node}", backend_id=backend_id,
        )

    async def _load_shared_background(
        self, model_id: str, backend_type: str, node: str, backend_id: str, estimated: float, copies: int = 1,
    ):
        from app.services.llm_gpu_tracker import llm_gpu_tracker
        from app.services.llm_model_registry import llm_model_registry
        from app.services.llm_pod_manager import llm_pod_manager

        event = asyncio.Event()
        self._loading_locks[model_id] = event
        try:
            success, pod = await llm_pod_manager.ensure_pod(backend_type, node, gpu_count=copies)
            if not success or pod is None:
                llm_model_registry.update_model_state(
                    model_id, ModelState.deployable, error=f"The {backend_type} pod on {node} did not start")
                return
            try:
                await self.keep_shared_pod_limit(backend_type, node)
            except (gpu_holds.HoldError, GpuLimitError) as e:
                llm_model_registry.update_model_state(model_id, ModelState.deployable, error=str(e))
                return
            port = llm_backend_types.require(backend_type).port
            async with httpx.AsyncClient(timeout=self.SHARED_LOAD_TIMEOUT) as http:
                resp = await http.post(f"http://{pod.pod_ip}:{port}{SHARED_POD_ADMIN}/models",
                                       json={"model_id": model_id})
            if resp.status_code != 200:
                llm_model_registry.update_model_state(
                    model_id, ModelState.deployable,
                    error=f"The {backend_type} pod on {node} refused it: HTTP {resp.status_code}: {resp.text[:400]}")
                return
            llm_model_registry.update_model_state(model_id, ModelState.available, backend_id)
            llm_gpu_tracker.record_allocation(model_id, backend_id, estimated, node_name=node, slots=copies)
            logger.info(f"Model '{model_id}' loaded on {backend_id} ({estimated} GiB, {copies} copies)")
        except Exception as e:
            logger.error(f"Shared load of {model_id} on {node} failed: {e}")
            llm_model_registry.update_model_state(model_id, ModelState.deployable, error=str(e))
        finally:
            event.set()
            self._loading_locks.pop(model_id, None)

    def load_again_shared(self, model_id: str) -> None:
        """Load a model again on the node's pod that serves several models, which answers and no longer lists it:
        the pod started again, and starts empty. The model is loading until the pod has it. It keeps its
        allocation, and the pod's hold, which counted it; a pod that refuses it leaves it deployable, with the
        pod's reason. Called from the registry's reconcile, inside the event loop."""
        from app.services.llm_model_registry import llm_model_registry

        entry = llm_model_registry.get_model(model_id)
        backend_id = entry.backend_id
        llm_model_registry.update_model_state(model_id, ModelState.loading, backend_id)
        logger.info(f"The pod of {backend_id} no longer lists {model_id}: it started again; loading it there again")
        asyncio.get_running_loop().create_task(self._load_again_shared(model_id, backend_id))

    async def _load_again_shared(self, model_id: str, backend_id: str) -> None:
        from app.services.llm_backend_discovery import llm_backend_discovery
        from app.services.llm_gpu_tracker import llm_gpu_tracker
        from app.services.llm_model_registry import llm_model_registry

        backend = llm_backend_discovery.get_backend(backend_id)
        if backend is None:
            refused = f"the pod of {backend_id} stopped before the model was loaded on it again"
        else:
            try:
                async with httpx.AsyncClient(timeout=self.SHARED_LOAD_TIMEOUT) as http:
                    resp = await http.post(f"{backend.url}{SHARED_POD_ADMIN}/models", json={"model_id": model_id})
                refused = None if resp.status_code == 200 else f"HTTP {resp.status_code}: {resp.text[:400]}"
            except httpx.HTTPError as e:
                refused = f"the pod did not answer: {type(e).__name__}: {e}"
        if refused is None:
            llm_model_registry.update_model_state(model_id, ModelState.available, backend_id)
            logger.info(f"Model '{model_id}' loaded again on {backend_id}")
            return
        llm_model_registry.update_model_state(
            model_id, ModelState.deployable,
            error=f"The pod of {backend_id} started again without it, and did not load it again: {refused}")
        llm_gpu_tracker.release_allocation(model_id)
        logger.warning(f"Model '{model_id}' was not loaded again on {backend_id}: {refused}")

    async def _unload_shared(self, model_id: str, backend_type: str, node: str) -> Optional[str]:
        """Ask the node's shared pod to unload the model; the reason it could not, or None. A base whose memory was
        counted with this model moves to another model on the same base."""
        from app.services.llm_backend_discovery import llm_backend_discovery
        from app.services.llm_gpu_tracker import llm_gpu_tracker
        from app.services.llm_model_registry import llm_model_registry

        # The pod as discovery knows it: an unload never starts one
        backend = llm_backend_discovery.get_backend(f"{backend_type}-{node}")
        if backend is None:
            return f"the {backend_type} pod on {node} is not running"
        try:
            async with httpx.AsyncClient(timeout=120) as http:
                resp = await http.post(f"{backend.url}{SHARED_POD_ADMIN}/models/unload", json={"model_id": model_id})
        except httpx.HTTPError as e:
            # A pod that does not answer (a request it serves holds it) has not unloaded the model
            return f"the pod did not answer the unload: {type(e).__name__}: {e}"
        if resp.status_code not in (200, 404):
            return f"HTTP {resp.status_code}: {resp.text[:300]}"
        entry = llm_model_registry.get_model(model_id)
        allocs = llm_gpu_tracker._allocations.get(node, [])
        mine = next((a for a in allocs if a.model_id == model_id), None)
        base_id = getattr(entry, "base_model", None)
        if mine is not None and base_id is not None:
            # The allocation counts the model once on each of the pod's GPUs (its slots)
            base_share = mine.estimated_memory_gb - (self._weight_gb(entry) or 0.0) * mine.slots
            heir = next((a for a in allocs if a.model_id != model_id and getattr(
                llm_model_registry.get_model(a.model_id), "base_model", None) == base_id), None)
            if heir is not None and base_share > 0.05:
                llm_gpu_tracker.record_allocation(heir.model_id, heir.backend_id,
                                                  round(heir.estimated_memory_gb + base_share, 1), node_name=node)
        return None

    async def _load_performance(
        self, model_id: str,
        backend: Optional[str] = None, node: Optional[str] = None,
        max_context_length: Optional[int] = None,
        num_speculative_tokens: Optional[int] = None,
        gpus: Optional[int] = None,
        overrides: LoadOverrides = LoadOverrides(),
    ) -> ModelLoadResponse:
        from app.services.llm_backend_discovery import llm_backend_discovery
        from app.services.llm_model_registry import llm_model_registry
        from app.services.llm_gpu_tracker import llm_gpu_tracker
        from app.services.llm_pod_manager import llm_pod_manager

        entry = llm_model_registry.get_model(model_id)
        if entry is None:
            return ModelLoadResponse(
                model_id=model_id, state=ModelState.registered,
                message=f"Model '{model_id}' not found"
            )

        if not node:
            return ModelLoadResponse(
                model_id=model_id, state=ModelState.deployable,
                message="A target node is required to load a model"
            )

        perf_type = backend

        # A one-model backend's pod serves one model, and each model gets its
        # own Deployment on the node. Whether a second model fits beside the
        # first is the memory plan's decision below.
        #
        # Engines on one node start one at a time: an engine sizes its cache
        # from the memory it sees used while it starts, and counts what
        # another engine allocates in the same moment as its own.
        starting = next(
            (
                m.id for m in llm_model_registry.list_models()
                if m.id != model_id
                and m.state == ModelState.loading
                and parse_backend_id(m.backend_id or "")[1] == node
                and not is_shared_backend_id(m.backend_id)
            ),
            None,
        )
        if starting:
            return ModelLoadResponse(
                model_id=model_id, state=ModelState.deployable,
                message=(
                    f"'{starting}' is starting on {node}; load this model "
                    f"when that one is available or has failed"
                ),
            )

        # Measure the real checkpoint size (cached on the entry) before sizing,
        # so multimodal/mixed-precision weights aren't under-counted and the
        # derived gpu_memory_utilization can't fall below the weight footprint.
        await self._ensure_measured_weight(entry)

        # DFlash speculative decoding loads a separate drafter model into the same
        # vLLM process. Resolve it once: its weight feeds sizing, and its MLflow
        # path is injected into --speculative-config below. Refuse the load if it
        # can't be resolved — the pod loads from the JuiceFS mount, not an HF id.
        try:
            drafter_entry, drafter_path = await self._resolve_dflash_drafter(entry)
        except ValueError as e:
            llm_model_registry.update_model_state(
                model_id, ModelState.deployable, error=str(e)
            )
            return ModelLoadResponse(
                model_id=model_id, state=ModelState.deployable, message=str(e)
            )
        drafter_gb = (self._weight_gb(drafter_entry) or 0.0) if drafter_entry else 0.0

        # A calibration measured the model as it is served, drafter included.
        calibrated = self._calibrated_memory(entry, max_context_length, node)
        # Else the estimate, or what the model took when it was served with this setting before
        # (llm_memory_record) when that is more (_memory_plan)
        measured = None if calibrated else self._measured(entry, perf_type, node, max_context_length)
        if calibrated:
            share_gb, estimated_memory = calibrated
        else:
            share_gb = None
            estimated_memory = self._estimate_memory(
                entry, max_context_length, extra_weight_gb=drafter_gb
            )
            if measured:
                estimated_memory = max(estimated_memory, measured.node_gb(llm_gpu_tracker.memory_type(node)))
        host_cache = self._node_host_cache_gb(perf_type, node)
        estimated_memory = round(estimated_memory + host_cache, 2)
        if overrides.memory_gb is not None:
            # The caller's figure is the whole of what the load takes
            calibrated, share_gb, measured = None, None, None
            estimated_memory = round(overrides.memory_gb, 2)
        # The caller's GPUs, on a node of discrete GPUs: the estimate does not
        # refuse the load, and vLLM fails by itself when the model does not fit
        chosen = gpus is not None and not llm_gpu_tracker.is_uma(node)
        if gpus is not None and llm_gpu_tracker.is_uma(node) and gpus != 1:
            return ModelLoadResponse(
                model_id=model_id, state=ModelState.deployable,
                message=f"{node}'s GPU shares the system's memory, and a load there takes its one GPU; gpus is 1",
            )
        gpu_count = gpus if chosen else self._gpus_needed(estimated_memory, node)

        # Architecture-aware sizing: translate the footprint into vLLM/pod knobs
        # consistent with the node's memory architecture, AI budget, and the
        # slots/memory already in use by co-resident models on the chosen node.
        # weight_gb covers target + drafter so the util floor fits both.
        sizing = await llm_gpu_tracker.plan_sizing(
            node, estimated_memory, gpu_count,
            weight_gb=(self._weight_gb(entry) or 0.0) + drafter_gb,
            share_gb=share_gb,
            estimate_binds=not chosen,
            takes_share=llm_backend_types.require(perf_type).gpu_memory_share and overrides.memory_gb is None,
            host_cache_gb=llm_backend_types.require(perf_type).host_cache_gib,
            pod_peak_gb=measured.pod_peak_gb if measured else None,
            utilization=overrides.gpu_memory_utilization,
            pod_mem_gb=overrides.pod_memory_gb,
        )

        # Node-safety rail: if it won't fit the operator-chosen node, refuse here
        # — never issue a load that would exceed the node's budget/quota.
        if not sizing.get("fits", False):
            reason = sizing.get("reason", f"Model does not fit node {node}")
            llm_model_registry.update_model_state(
                model_id, ModelState.deployable, error=reason
            )
            return ModelLoadResponse(
                model_id=model_id, state=ModelState.deployable, message=reason
            )

        # Secondary safety: confirm the node actually has free memory right now
        # (metrics-based — catches real usage the budget bookkeeping can't see).
        # With the caller's GPUs, the engine finds out instead.
        can_load, reason = (True, None) if chosen else await llm_gpu_tracker.check_can_load(
            estimated_memory, node_name=node, measured=calibrated is not None
        )
        if not can_load:
            llm_model_registry.update_model_state(
                model_id, ModelState.deployable, error=reason
            )
            return ModelLoadResponse(
                model_id=model_id, state=ModelState.deployable,
                message=f"Insufficient GPU resources: {reason}",
            )

        payload: dict = {"model_id": model_id, "task": entry.task}
        if entry.stop_tokens:
            payload["stop_tokens"] = entry.stop_tokens
        if entry.reasoning_format:
            payload["reasoning_format"] = entry.reasoning_format
        if entry.tool_use:
            payload["tool_use"] = entry.tool_use
        if getattr(entry, "tool_call_parser", None):
            payload["tool_call_parser"] = entry.tool_call_parser
        if getattr(entry, "speculative_config", None):
            spec_cfg = entry.speculative_config
            if drafter_path:
                # Swap the drafter's catalog id for its resolved JuiceFS/MLflow path.
                spec_cfg = self._inject_drafter_path(spec_cfg, drafter_path)
            if num_speculative_tokens is not None:
                # Per-load override of the catalog's default k (e.g. tune DFlash).
                spec_cfg = self._set_num_speculative_tokens(spec_cfg, num_speculative_tokens)
            payload["speculative_config"] = spec_cfg
        if getattr(entry, "enforce_eager", False):
            payload["enforce_eager"] = True
        if getattr(entry, "publisher", None):
            payload["publisher"] = entry.publisher
        server_args = list(getattr(entry, "server_args", None) or []) + list(overrides.extra_server_args or [])
        if server_args:
            payload["server_args"] = server_args
        if max_context_length:
            payload["max_context_length"] = max_context_length
        if sizing.get("gpu_memory_utilization") is not None:
            payload["gpu_memory_utilization"] = sizing["gpu_memory_utilization"]
        if sizing.get("pod_mem_limit_gb"):
            payload["pod_mem_limit_gb"] = sizing["pod_mem_limit_gb"]
        if sizing.get("tensor_parallel_size"):
            payload["tensor_parallel_size"] = sizing["tensor_parallel_size"]
        if (llm_backend_types.require(perf_type).gpu_memory_share and sizing.get("engine_gb") is not None
                and overrides.memory_gb is None):
            payload["engine_gb"] = sizing["engine_gb"]
        if not overrides.gpu_limit:
            payload["gpu_limit"] = False
        if overrides.memory_gb is not None:
            payload["booked_gb"] = estimated_memory

        backend_id =f"{perf_type}-{node}/{model_slug(model_id)}"
        llm_model_registry.update_model_state(model_id, ModelState.loading, backend_id)
        if calibrated:
            from app.services.llm_gpu_tracker import CALIBRATED_MARGIN_GB
            planned_gb = round(estimated_memory + CALIBRATED_MARGIN_GB, 2)
        else:
            planned_gb = estimated_memory
        self._planned_gb[model_id] = round(max(planned_gb, payload.get("engine_gb") or 0.0), 2)

        asyncio.create_task(
            self._load_performance_background(
                model_id, perf_type, node, gpu_count, payload, estimated_memory
            )
        )

        message = f"Loading on {node} with a {max_context_length} token context; this takes some minutes"
        if overrides.any():
            message += (f". Set for this load: {estimated_memory:.1f} GiB booked and held, engine share "
                        f"{sizing.get('gpu_memory_utilization')}, pod memory limit {sizing.get('pod_mem_limit_gb')} GiB, "
                        f"GPU memory limit {'on' if overrides.gpu_limit else 'off'}"
                        + (f", engine arguments {' '.join(overrides.extra_server_args)}"
                           if overrides.extra_server_args else ""))
        if chosen:
            message += (f". On {gpu_count} GPU{'s' if gpu_count != 1 else ''} as asked, each given "
                        f"{sizing['gpu_memory_utilization']:.2f} of its memory")
            if not sizing.get("estimate_fits"):
                message += (f"; the estimate, ~{estimated_memory:.1f} GB, says it does not fit them, and vLLM "
                            "fails by itself if it does not")
        return ModelLoadResponse(
            model_id=model_id, state=ModelState.loading, message=message, backend_id=backend_id,
        )

    async def _load_performance_background(
        self, model_id: str, perf_type: str, node: str,
        gpu_count: int, payload: dict, estimated_memory: float,
    ):
        """Create the deployment and return. Reconciliation handles the rest."""
        from app.services.llm_model_registry import llm_model_registry
        from app.services.llm_pod_manager import llm_pod_manager

        try:
            # The catalog's task (text-generation, automatic-speech-recognition,
            # text-to-image, ...), for a server that serves several kinds.
            model_env = {"MODEL_ID": model_id, "TASK": payload["task"]}
            if payload.get("stop_tokens"):
                model_env["STOP_TOKENS"] = json_mod.dumps(payload["stop_tokens"])
            if payload.get("reasoning_format"):
                model_env["REASONING_FORMAT"] = payload["reasoning_format"]
            if payload.get("tool_use"):
                model_env["TOOL_USE"] = "true"
            if payload.get("tool_call_parser"):
                model_env["TOOL_CALL_PARSER"] = payload["tool_call_parser"]
            if payload.get("max_context_length"):
                model_env["MAX_CONTEXT_LENGTH"] = str(payload["max_context_length"])
            if payload.get("speculative_config"):
                model_env["SPECULATIVE_CONFIG"] = payload["speculative_config"]
            if payload.get("enforce_eager"):
                model_env["ENFORCE_EAGER"] = "true"
            if payload.get("publisher"):
                model_env["PACKAGE_PUBLISHER"] = payload["publisher"]["namespace"]
                model_env["PACKAGE_PUBLISHER_KEY"] = payload["publisher"]["key_sha256"]
            if payload.get("server_args"):
                model_env["SERVER_ARGS"] = json_mod.dumps(payload["server_args"])
            if payload.get("gpu_memory_utilization") is not None:
                model_env["VLLM_GPU_MEMORY_UTILIZATION"] = str(
                    payload["gpu_memory_utilization"]
                )
            if payload.get("tensor_parallel_size"):
                model_env["TENSOR_PARALLEL_SIZE"] = str(payload["tensor_parallel_size"])
            if payload.get("booked_gb") is not None:
                model_env["BOOKED_MEMORY_GB"] = str(payload["booked_gb"])

            # The pod's GPUs are the Scheduler's to give: the model takes its turn among the work on the node
            from app.services import gpu_holds

            self._awaiting_gpus.add(model_id)
            try:
                per_gpu, beside = self._hold_memory(node, gpu_count, estimated_memory, payload.get("engine_gb"))
                share = payload.get("engine_gb") and payload.get("gpu_memory_utilization") is not None
                if share:
                    # The pod keeps to its hold's memory (gpu_holds.gpu_limit): the server's share is
                    # LIMITED_SHARE of the limit, and the rest of the limit is room for what it does not count
                    from app.services.llm_gpu_tracker import llm_gpu_tracker

                    per_gpu = round(per_gpu / LIMITED_SHARE, 2)
                    if not llm_gpu_tracker.is_uma(node):
                        # On a GPU of its own memory the server reads the limit as the GPU's memory, and its share
                        # is of the limit. On a GPU that shares the system's memory vLLM reads the system's memory
                        # (seen on the GB10), and the share planned of the whole stays.
                        engine_per_gpu = payload["engine_gb"] / gpu_count
                        model_env["VLLM_GPU_MEMORY_UTILIZATION"] = str(round(engine_per_gpu / per_gpu, 3))
                try:
                    hold = await gpu_holds.ask(model_id, node, gpu_count, per_gpu, beside)
                    gpu_ids = await gpu_holds.granted(hold["id"])
                    limit = await gpu_holds.gpu_limit(hold["id"]) if payload.get("gpu_limit", True) else None
                except gpu_holds.HoldError as e:
                    llm_model_registry.update_model_state(model_id, ModelState.deployable, error=str(e))
                    return

                success, _ = await llm_pod_manager.ensure_pod(
                    perf_type, node, gpu_count=gpu_count, model_env=model_env,
                    model_id=model_id,
                    mem_limit_gb=payload.get("pod_mem_limit_gb"),
                    wait_ready=False,
                    gpu_ids=gpu_ids, hold_id=hold["id"], gpu_limit=limit,
                )
            finally:
                self._awaiting_gpus.discard(model_id)
            if not success:
                await gpu_holds.end(hold["id"])
                llm_model_registry.update_model_state(
                    model_id, ModelState.deployable,
                    error=f"Failed to create {perf_type} deployment on {node}",
                )
                return
            # A load cancelled before its Deployment existed deleted nothing; the
            # Deployment made since is deleted now
            entry = llm_model_registry.get_model(model_id)
            if entry is None or entry.state != ModelState.loading or \
                    entry.backend_id != f"{perf_type}-{node}/{model_slug(model_id)}":
                await llm_pod_manager.delete_pod(perf_type, node, model_id)
                logger.info(f"The load of {model_id} on {node} was cancelled; its Deployment was deleted")
                return

            logger.info(
                f"Deployment created for {model_id} on {perf_type}/{node}, "
                f"reconciliation will promote to available"
            )
        except Exception as e:
            logger.error(f"Performance load failed for {model_id}: {e}")
            llm_model_registry.update_model_state(
                model_id, ModelState.deployable, error=str(e)
            )

    @staticmethod
    def _hold_memory(node: str, gpu_count: int, estimated_memory: float,
                     engine_gb: Optional[float] = None) -> tuple:
        """(the memory a model's pod takes on each of its GPUs, the memory it takes beside it), in GiB, as its
        hold says them to the Scheduler: the gateway's figure for the model's footprint, or, for a server that
        takes a share of the GPU's memory whatever the model needs (engine_gb, the share over all its GPUs),
        that share when it is larger. Whole on a node whose GPU takes its memory from the system's, spread over
        its GPUs on a node of GPUs with memory of their own. The Scheduler counts a hold by this figure until the
        GPU reports the pod's memory, so a hold below what the server takes lets other work onto memory it is
        about to take."""
        from app.services.llm_gpu_tracker import llm_gpu_tracker

        taken = max(estimated_memory, engine_gb or 0.0)
        if llm_gpu_tracker.memory_type(node) == "uma":
            return round(taken, 2), 0
        return round(taken / gpu_count, 2), 0

    async def give_up(self, hold_id: str, model_id: str, needed_for: str) -> str:
        """The Scheduler asks for the GPUs of a model's hold, for work of a higher priority: the model's pod is
        stopped, its Deployment kept to start again, and the hold released. Returns what was done. Asked again
        while the pod is stopped already, the hold is released again."""
        from app.services import gpu_holds
        from app.services.llm_gpu_tracker import llm_gpu_tracker
        from app.services.llm_model_registry import llm_model_registry
        from app.services.llm_pod_manager import llm_pod_manager

        if (await gpu_holds.get(hold_id))["status"] != "stopping":
            return "the hold is not asked to give its GPUs up; nothing was done"
        entry = llm_model_registry.get_model(model_id)
        if entry is None:
            # The hold of a pod that serves several models is named after the pod
            pod_type, pod_node = parse_backend_id(model_id)
            pod = llm_backend_types.get(pod_type) if pod_type else None
            if pod is not None and pod.shared and pod_node:
                return await self._give_up_shared(hold_id, pod_type, pod_node, needed_for)
        backend_type, node = parse_backend_id((entry.backend_id or "") if entry else "")
        described = llm_backend_types.get(backend_type) if backend_type else None
        if entry is None or described is None or not node or described.shared:
            # No pod of this hold is the gateway's to stop: the hold is ended, so that nothing waits for it
            await gpu_holds.end(hold_id)
            return f"the gateway serves no model {model_id} on a pod of its own; the hold was ended"
        kept = await asyncio.to_thread(llm_pod_manager.give_up, backend_type, node, model_id)
        if kept != hold_id:
            await gpu_holds.end(hold_id)
            return f"the pod of {model_id} is not on this hold's GPUs; the hold was ended"
        if entry.state in (ModelState.available, ModelState.loading):
            llm_model_registry.update_model_state(
                model_id, ModelState.deployable,
                error=f"unloaded to make room for {needed_for}; it is loaded again when its GPUs are free")
            entry._loading_since = None
            entry._unloaded_from = entry.backend_id
            llm_gpu_tracker.release_allocation(model_id)
        await gpu_holds.release(hold_id)
        return f"{model_id} was unloaded from {node}, and is loaded again when its GPUs are free"

    async def _give_up_shared(self, hold_id: str, backend_type: str, node: str, needed_for: str) -> str:
        """give_up, of a node's pod that serves several models: the pod is stopped with the ids of its models
        kept on its Deployment, and they are loaded again when the hold has GPUs."""
        from app.services import gpu_holds
        from app.services.llm_gpu_tracker import llm_gpu_tracker
        from app.services.llm_model_registry import llm_model_registry
        from app.services.llm_pod_manager import llm_pod_manager

        backend_id = f"{backend_type}-{node}"
        on_it = [a.model_id for a in llm_gpu_tracker._allocations.get(node, []) if a.backend_id == backend_id]
        kept = await asyncio.to_thread(llm_pod_manager.give_up, backend_type, node, None, on_it)
        if kept != hold_id:
            await gpu_holds.end(hold_id)
            return f"the {backend_type} pod on {node} is not on this hold's GPUs; the hold was ended"
        for model_id in on_it:
            llm_model_registry.update_model_state(
                model_id, ModelState.deployable,
                error=f"unloaded to make room for {needed_for}; it is loaded again when its GPUs are free")
            llm_gpu_tracker.release_allocation(model_id)
        await gpu_holds.release(hold_id)
        return (f"the {backend_type} pod on {node} was stopped with {len(on_it)} models, which are loaded again "
                "when its GPUs are free")

    async def unload_model(self, model_id: str, force: bool = False) -> ModelLoadResponse:
        from app.services.llm_model_registry import llm_model_registry
        from app.services.llm_gpu_tracker import llm_gpu_tracker
        from app.services.llm_ollama_client import ollama_client
        from app.services.llm_pod_manager import llm_pod_manager

        entry = llm_model_registry.get_model(model_id)
        if entry is None:
            return ModelLoadResponse(
                model_id=model_id, state=ModelState.registered,
                message=f"Model '{model_id}' not found"
            )

        if entry.state == ModelState.loading:
            return await self._cancel_load(entry)
        if entry.state != ModelState.available:
            return ModelLoadResponse(
                model_id=model_id, state=entry.state,
                message=f"Model is not loaded (state: {entry.state.value})"
            )

        backend_id = entry.backend_id or ""
        backend_type, node = parse_backend_id(backend_id)

        llm_model_registry.update_model_state(model_id, ModelState.unloading, backend_id)

        described = llm_backend_types.get(backend_type)
        if described is not None and described.driver == DRIVER_SHARED_POD and node:
            refused = await self._unload_shared(model_id, backend_type, node)
            if refused:
                llm_model_registry.update_model_state(model_id, ModelState.available, backend_id)
                return ModelLoadResponse(model_id=model_id, state=ModelState.available,
                                         message=f"The {backend_type} pod on {node} did not unload it: {refused}")
        if described is not None and described.driver == DRIVER_OLLAMA and node:
            models = await ollama_client.list_models(node=node)
            model_names = [m.get("name", "") for m in models]
            ollama_name = self._find_ollama_name(model_id, model_names)
            if not ollama_name and entry.serving_name:
                ollama_name = self._find_ollama_name(entry.serving_name, model_names)
            if not ollama_name:
                ollama_name = entry.serving_name or model_id_to_ollama_name(model_id)

            success = await ollama_client.unload_model(ollama_name, node=node)
            if not success:
                llm_model_registry.update_model_state(model_id, ModelState.available, backend_id)
                return ModelLoadResponse(
                    model_id=model_id, state=ModelState.available,
                    message="Failed to unload model from Ollama"
                )

        llm_model_registry.update_model_state(model_id, ModelState.deployable)
        # Discovery lists the model while its pod stops; the registry does not
        # take it for loaded again on that backend until discovery stops listing it
        entry._unloaded_from = backend_id
        llm_gpu_tracker.release_allocation(model_id)

        # A backend type no longer installed has no Deployment left to delete.
        if node and described is not None:
            remaining = [
                a for allocs in llm_gpu_tracker._allocations.values()
                for a in allocs
                if a.backend_id == backend_id
            ]
            if not remaining:
                logger.info(f"No models left on {backend_id}, deleting pod")
                await llm_pod_manager.delete_pod(
                    backend_type, node, None if described.shared else model_id
                )

        return ModelLoadResponse(
            model_id=model_id, state=ModelState.deployable,
            message="Model unloaded successfully"
        )


    async def _cancel_load(self, entry) -> ModelLoadResponse:
        """End a load in flight: a one-model pod's Deployment is deleted, its pod with it, whether it runs or waits
        to be scheduled, and the model is deployable again. A model loading into a shared pod or Ollama is loaded by
        the running server, which cannot be stopped halfway; it is unloaded once it is available."""
        from app.services.llm_gpu_tracker import llm_gpu_tracker
        from app.services.llm_model_registry import llm_model_registry
        from app.services.llm_pod_manager import llm_pod_manager

        backend_id = entry.backend_id or ""
        backend_type, node = parse_backend_id(backend_id)
        described = llm_backend_types.get(backend_type)
        if described is None or not node or described.shared:
            return ModelLoadResponse(
                model_id=entry.id, state=entry.state, backend_id=entry.backend_id,
                message=(f"The model is loading into the running {backend_type or 'backend'} server on "
                         f"{node or 'its node'}, which cannot be stopped halfway; unload it once it is available"),
            )
        if not await llm_pod_manager.delete_pod(backend_type, node, entry.id):
            return ModelLoadResponse(
                model_id=entry.id, state=entry.state, backend_id=entry.backend_id,
                message=f"The {described.display_name} Deployment of the load on {node} could not be deleted; "
                        "see control-llm's log",
            )
        llm_model_registry.update_model_state(entry.id, ModelState.deployable, error="the load was cancelled")
        entry._loading_since = None
        entry._unloaded_from = backend_id
        llm_gpu_tracker.release_allocation(entry.id)
        self._planned_gb.pop(entry.id, None)
        return ModelLoadResponse(
            model_id=entry.id, state=ModelState.deployable,
            message=f"Load cancelled: the {described.display_name} Deployment on {node} was deleted",
        )

    async def _resolve_gguf_path(self, model_id: str) -> Optional[str]:
        mlflow_url = settings.MLFLOW_TRACKING_URI
        token = await self._get_mlflow_token()
        if not token:
            logger.error("Cannot get MLflow auth token")
            return None

        headers = {"Authorization": f"Bearer {token}"}
        model_name = model_id.replace("/", "-")

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.get(
                    f"{mlflow_url}/api/2.0/mlflow/model-versions/search",
                    params={"filter": f"name='{model_name}'"},
                    headers=headers,
                )
                resp.raise_for_status()
                versions = resp.json().get("model_versions", [])
                if not versions:
                    logger.warning(f"Model '{model_name}' not found in MLflow registry")
                    return None

                latest = max(versions, key=lambda v: int(v["version"]))
                run_id = latest["run_id"]

                resp = await client.get(
                    f"{mlflow_url}/api/2.0/mlflow/runs/get",
                    params={"run_id": run_id},
                    headers=headers,
                )
                resp.raise_for_status()
                experiment_id = resp.json()["run"]["info"]["experiment_id"]

            model_dir = f"{MLFLOW_ARTIFACT_BASE}/{experiment_id}/{run_id}/artifacts/model"

            gguf_file = await self._find_gguf_filename(run_id, token)
            if gguf_file:
                return f"{model_dir}/{gguf_file}"

            logger.warning(f"No GGUF file found for run {run_id}")
            return None

        except Exception as e:
            logger.error(f"Failed to resolve GGUF path for {model_id}: {e}")
            return None

    async def _find_gguf_filename(self, run_id: str, token: str) -> Optional[str]:
        mlflow_url = settings.MLFLOW_TRACKING_URI
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.get(
                    f"{mlflow_url}/api/2.0/mlflow/artifacts/list",
                    params={"run_id": run_id, "path": "model"},
                    headers={"Authorization": f"Bearer {token}"},
                )
                if resp.status_code == 200:
                    files = resp.json().get("files", [])
                    for f in files:
                        path = f.get("path", "")
                        if path.endswith(".gguf"):
                            return path.split("/")[-1]
        except Exception as e:
            logger.debug(f"MLflow artifact list failed: {e}")
        return None

    # Weight files whose byte sizes sum to the real checkpoint footprint.
    _WEIGHT_EXTS = (".safetensors", ".bin", ".gguf", ".pt", ".pth")

    async def _resolve_run_id(self, model_id: str, token: str) -> Optional[str]:
        """Resolve a model's latest MLflow run_id from the registry."""
        mlflow_url = settings.MLFLOW_TRACKING_URI
        model_name = model_id.replace("/", "-")
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.get(
                    f"{mlflow_url}/api/2.0/mlflow/model-versions/search",
                    params={"filter": f"name='{model_name}'"},
                    headers={"Authorization": f"Bearer {token}"},
                )
                resp.raise_for_status()
                versions = resp.json().get("model_versions", [])
                if not versions:
                    return None
                return max(versions, key=lambda v: int(v["version"]))["run_id"]
        except Exception as e:
            logger.debug(f"MLflow run_id resolve failed for {model_id}: {e}")
            return None

    @staticmethod
    def _dflash_drafter_id(spec_config) -> Optional[str]:
        """The drafter model id referenced by a DFlash speculative_config.

        Returns the catalog id of the drafter when the config selects DFlash and
        names the drafter by id (not an already-resolved /path); else None. MTP /
        non-speculative configs return None (their drafter is the model's own head).
        """
        if not spec_config:
            return None
        try:
            cfg = json_mod.loads(spec_config)
        except (ValueError, TypeError):
            return None
        if cfg.get("method") != "dflash":
            return None
        ref = cfg.get("model") or cfg.get("drafter")
        if ref and not str(ref).startswith("/"):
            return str(ref)
        return None

    @staticmethod
    def _inject_drafter_path(spec_config: str, drafter_path: str) -> str:
        """Rewrite a DFlash speculative_config's drafter reference to a concrete path."""
        cfg = json_mod.loads(spec_config)
        cfg["model"] = drafter_path
        cfg.pop("drafter", None)
        return json_mod.dumps(cfg)

    @staticmethod
    def _set_num_speculative_tokens(spec_config: str, n: int) -> str:
        """Override the speculative draft depth (k) in a speculative_config JSON."""
        cfg = json_mod.loads(spec_config)
        cfg["num_speculative_tokens"] = int(n)
        return json_mod.dumps(cfg)

    async def _resolve_artifact_dir(self, model_id: str, token: str) -> Optional[str]:
        """A model's MLflow artifact 'model' dir, as the vLLM pod sees it on JuiceFS."""
        run_id = await self._resolve_run_id(model_id, token)
        if not run_id:
            return None
        mlflow_url = settings.MLFLOW_TRACKING_URI
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.get(
                    f"{mlflow_url}/api/2.0/mlflow/runs/get",
                    params={"run_id": run_id},
                    headers={"Authorization": f"Bearer {token}"},
                )
                resp.raise_for_status()
                experiment_id = resp.json()["run"]["info"]["experiment_id"]
        except Exception as e:
            logger.error(f"Failed to resolve artifact dir for {model_id}: {e}")
            return None
        return f"{MLFLOW_ARTIFACT_BASE}/{experiment_id}/{run_id}/artifacts/model"

    async def _resolve_dflash_drafter(self, entry):
        """Resolve a target's DFlash drafter: its registry entry (for sizing) and
        its concrete MLflow path (for --speculative-config).

        Returns (drafter_entry, drafter_path), or (None, None) when the target
        doesn't use DFlash. Raises ValueError when a drafter is referenced but
        isn't registered/mirrored or its path can't be resolved — the gateway
        refuses the load rather than ship an unusable HF id to the pod.
        """
        drafter_id = self._dflash_drafter_id(getattr(entry, "speculative_config", None))
        if not drafter_id:
            return None, None
        from app.services.llm_model_registry import llm_model_registry
        drafter = llm_model_registry.get_model(drafter_id)
        if drafter is None:
            raise ValueError(
                f"DFlash drafter '{drafter_id}' is not mirrored/registered — "
                f"mirror it before loading a model that uses it"
            )
        # Resolve the drafter's artifact path, retrying transient MLflow/token
        # blips before refusing (rapid repeated Keycloak grants were a flake
        # source). One token per attempt, reused for path + weight measure to
        # minimise round-trips; the critical path (token + dir) runs first, then
        # the best-effort weight measure. Each failed attempt is logged — never a
        # silent None.
        path = None
        last_reason = "unknown"
        for attempt in range(3):
            token = await self._get_mlflow_token()
            if not token:
                last_reason = "MLflow token grant returned no token"
            else:
                path = await self._resolve_artifact_dir(drafter_id, token)
                if path:
                    if not getattr(drafter, "weight_bytes", None):
                        try:
                            await self._ensure_measured_weight(drafter, token=token)
                        except Exception as e:
                            logger.debug(f"Drafter weight measure failed (non-fatal): {e}")
                    break
                last_reason = "MLflow returned no run/version for the drafter"
            logger.warning(
                f"DFlash drafter '{drafter_id}' resolve attempt {attempt + 1}/3 "
                f"failed: {last_reason}"
            )
            if attempt < 2:
                await asyncio.sleep(1.5 * (attempt + 1))
        if not path:
            raise ValueError(
                f"Could not resolve the MLflow artifact path for DFlash drafter "
                f"'{drafter_id}' after 3 attempts ({last_reason})"
            )
        return drafter, path

    async def _measure_weight_bytes(self, model_id: str, token: Optional[str] = None) -> Optional[int]:
        """Sum the on-disk weight-file sizes from MLflow = real checkpoint size.

        Avoids the params×dtype under-count for multimodal / mixed-precision
        checkpoints. Returns None if the model/artifacts can't be resolved (the
        caller falls back to the heuristic). A caller may pass an existing MLflow
        `token` to avoid an extra Keycloak grant.
        """
        token = token or await self._get_mlflow_token()
        if not token:
            return None
        run_id = await self._resolve_run_id(model_id, token)
        if not run_id:
            return None
        mlflow_url = settings.MLFLOW_TRACKING_URI
        total = 0
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.get(
                    f"{mlflow_url}/api/2.0/mlflow/artifacts/list",
                    params={"run_id": run_id, "path": "model"},
                    headers={"Authorization": f"Bearer {token}"},
                )
                if resp.status_code != 200:
                    return None
                for f in resp.json().get("files", []):
                    if f.get("is_dir"):
                        continue
                    if str(f.get("path", "")).lower().endswith(self._WEIGHT_EXTS):
                        total += int(f.get("file_size") or 0)
        except Exception as e:
            logger.debug(f"MLflow weight-size measure failed for {model_id}: {e}")
            return None
        return total or None

    async def _ensure_measured_weight(self, entry, token: Optional[str] = None) -> None:
        """Populate entry.weight_bytes from the real checkpoint when missing.

        Idempotent and best-effort: on any failure the sizing falls back to the
        params×dtype heuristic (with the plan_sizing floor as the safety net).
        An optional MLflow `token` is reused to avoid an extra Keycloak grant.
        """
        if getattr(entry, "weight_bytes", None):
            return
        wb = await self._measure_weight_bytes(entry.id, token=token)
        if wb:
            from app.services.llm_model_registry import llm_model_registry
            llm_model_registry.set_weight_bytes(entry.id, wb)
            entry.weight_bytes = wb
            logger.info(
                f"Measured weight size for {entry.id}: {wb / 1024**3:.2f} GiB "
                f"(was estimating from params/size)"
            )

    async def _get_mlflow_token(self) -> Optional[str]:
        token_url = os.getenv("MLFLOW_KEYCLOAK_TOKEN_URL")
        client_id = os.getenv("MLFLOW_KEYCLOAK_CLIENT_ID")
        client_secret = os.getenv("MLFLOW_CLIENT_SECRET")
        username = os.getenv("MLFLOW_AUTH_USERNAME")
        password = os.getenv("MLFLOW_AUTH_PASSWORD")

        if not all([token_url, client_id, client_secret, username, password]):
            logger.error("Missing MLflow auth credentials")
            return None

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(
                    token_url,
                    data={
                        "grant_type": "password",
                        "client_id": client_id,
                        "client_secret": client_secret,
                        "username": username,
                        "password": password,
                        "scope": "openid",
                    },
                )
                resp.raise_for_status()
                return resp.json()["access_token"]
        except Exception as e:
            logger.error(f"Failed to get MLflow token: {e}")
            return None

    def _find_ollama_name(self, model_id: str, available: list[str]) -> Optional[str]:
        for name in available:
            if name == model_id or name.startswith(f"{model_id}:"):
                return name
        short = model_id.split("/")[-1] if "/" in model_id else model_id
        for name in available:
            if name == short or name.startswith(f"{short}:"):
                return name
        return None

    def _weight_gb(self, entry) -> Optional[float]:
        """Weight footprint in GiB.

        Prefer the real measured checkpoint size (populated by
        _ensure_measured_weight) over the params×dtype heuristic, which
        under-counts multimodal / mixed-precision weights (vision encoder,
        non-quantized embeddings/lm_head). Falls back to the parsed catalog size.
        A checkpoint that vLLM quantizes while loading takes the share of
        served_weight_share.
        """
        if entry is None:
            return None
        share = served_weight_share(entry)
        measured_bytes = getattr(entry, "weight_bytes", None)
        if measured_bytes:
            return share * measured_bytes / (1024 ** 3)
        if getattr(entry, "params_b", None):
            return share * self._estimate_weight_gb(entry.params_b, entry.quantization)
        size_gb = self._estimate_weight_from_size(entry)
        return None if size_gb is None else share * size_gb

    def _estimate_memory(
        self, entry, max_context_length: Optional[int] = None,
        extra_weight_gb: float = 0.0,
    ) -> float:
        if entry is None:
            return 4.0

        weight_gb = self._weight_gb(entry)
        if weight_gb is None:
            return 4.0

        kv_cache_gb = self._estimate_kv_cache_gb(entry, max_context_length)

        overhead_gb = 1.0

        # extra_weight_gb covers a co-resident DFlash drafter model loaded into the
        # same vLLM process for speculative decoding (its weights occupy memory too).
        return round(weight_gb + extra_weight_gb + kv_cache_gb + overhead_gb, 1)

    # Bytes per weight of each quantization the catalogue names, matched in this order: NVFP4 before FP4,
    # W4A16 (4-bit weights, 16-bit activations) before the 16-bit formats, the 32-bit formats before F16.
    # Q4 and Q8 are GGUF's block formats with their scales; PQ2 packs two bits per weight.
    BYTES_PER_WEIGHT = (
        ("NVFP4", 0.5), ("FP4", 0.5), ("W4A16", 0.5), ("FP8", 1.0),
        ("FP32", 4.0), ("F32", 4.0), ("BF16", 2.0), ("FP16", 2.0), ("F16", 2.0),
        ("Q4", 0.56), ("Q8", 1.0), ("PQ2", 0.25), ("1.58", 0.2),
    )

    def _estimate_weight_gb(self, params_b: float, quantization: Optional[str]) -> float:
        """The weights' size from their count and their quantization (BF16 when the catalogue names none)."""
        quant = (quantization or "BF16").upper()
        for name, bytes_per_weight in self.BYTES_PER_WEIGHT:
            if name in quant:
                return params_b * bytes_per_weight
        raise ValueError(
            f"the quantization {quantization!r} has no size per weight in the gateway (BYTES_PER_WEIGHT of "
            f"llm_lifecycle.py); add it there, or give the model's weight_bytes in the catalogue"
        )

    def _estimate_weight_from_size(self, entry) -> Optional[float]:
        size = entry.size or ""
        quant = (entry.quantization or "").lower()

        size_gb = self._parse_size_gb(size)
        if not size_gb:
            return None

        is_gguf = any(
            st in ("ollama",) for st in (entry.server_type or [])
        ) and ("q4" in quant or "q8" in quant or "gguf" in quant or "q5" in quant or "q6" in quant)

        if is_gguf:
            return size_gb

        if "q4" in quant or "4bit" in quant:
            return size_gb * 0.3
        if "q8" in quant or "8bit" in quant:
            return size_gb * 0.55
        if "fp16" in quant or "f16" in quant:
            return size_gb * 0.55
        return size_gb * 0.35

    def _estimate_kv_cache_gb(self, entry, max_context_length: Optional[int] = None) -> float:
        """Estimate KV cache memory from model params and context length.

        Uses an empirical power-law fit against known transformer architectures
        (Llama, Qwen, Gemma) to approximate KV bytes per token, then scales
        by context length.  Ollama uses Q8 KV cache by default; vLLM/TensorRT
        use FP16.
        """
        context = max_context_length or getattr(entry, "context_length", None)
        if not context:
            return 0.0

        # Use active_params for MoE models (KV cache scales with hidden size,
        # not total expert params)
        params = getattr(entry, "active_params_b", None) or getattr(entry, "params_b", None)
        if not params:
            return 0.0

        # Empirical fit: KV bytes/token ≈ 48000 × params^0.45 (FP16 basis)
        #   7B → ~127KB (actual Llama 3 8B: 128KB)
        #   70B → ~330KB (actual Llama 3 70B: 320KB)
        kv_bytes_per_token = 48000 * (params ** 0.45)

        # Ollama quantizes KV cache to Q8 by default
        server_types = getattr(entry, "server_type", []) or []
        if "ollama" in server_types and "vllm" not in server_types:
            kv_bytes_per_token *= 0.5

        return kv_bytes_per_token * context / 1e9

    def _parse_size_gb(self, size: str) -> Optional[float]:
        s = size.lower().replace(" ", "").lstrip("~")
        if not s:
            return None
        try:
            if s.endswith("gb"):
                return float(s[:-2])
            if s.endswith("mb"):
                return float(s[:-2]) / 1024.0
            if s.endswith("b"):
                return float(s[:-1])
            return float(s)
        except ValueError:
            return None

    def _select_eviction_candidate(self, target_node: Optional[str] = None) -> Optional[str]:
        from app.services.llm_gpu_tracker import llm_gpu_tracker

        candidates = llm_gpu_tracker.get_eviction_candidates()
        if target_node:
            flexible = [
                c for c in candidates
                if is_shared_backend_id(c.backend_id) and c.node_name == target_node
            ]
        else:
            flexible = [c for c in candidates if is_shared_backend_id(c.backend_id)]
        if flexible:
            return flexible[0].model_id
        return None


llm_lifecycle = LLMLifecycleManager()
