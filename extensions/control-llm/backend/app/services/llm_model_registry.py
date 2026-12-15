# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: MIT

"""
LLM Model Registry

Maintains an in-memory cache of models from the platform catalog and MLflow.
Cross-references with backend discovery to determine model states.
Provides the fast resolve endpoint used by the Go proxy on every request.
"""

import asyncio
import logging
import os
from typing import Dict, List, Optional

from app.api.llm.schemas import (
    ModelEntry,
    ModelResolveResponse,
    ModelState,
    ModelTier,
)

from app.services.llm_backend_types import DRIVER_OLLAMA, llm_backend_types

logger = logging.getLogger(__name__)

# A model stuck `loading` past this deadline whose pod is Ready-but-model-absent
# (engine crashed and the wrapper fell back to idle) is treated as a failed load.
# This is a *backstop* — a genuinely crashed engine fails fast on its own (the
# wrapper's wait_for_backend exits → pod NotReady → detected as `failed`). So
# this must sit ABOVE the wrapper's own load wait (600s) AND above the slowest
# legitimate init; DFlash compiles + captures CUDA graphs for target *and*
# drafter (~336s observed, and more for bigger models), so 300s would kill a
# load that's still legitimately in progress. Default 660s, env-overridable.
LOAD_TIMEOUT_SECONDS = int(os.getenv("LLM_MODEL_LOAD_TIMEOUT_SECONDS", "1920"))


def _tier_of(backend_type: str) -> ModelTier:
    return ModelTier(llm_backend_types.require(backend_type).tier)


def served_name(entry: ModelEntry, backend_type: str) -> str:
    """The name a backend of this type serves the model under.

    An Ollama pod hosts several models, each under the catalog's
    serving_name. A one-model pod is started with MODEL_ID and serves the
    model under its id, so a model listed for both kinds has two names.
    """
    described = llm_backend_types.get(backend_type)
    if described is not None and described.driver == DRIVER_OLLAMA:
        return entry.serving_name or entry.id
    return entry.id


class LLMModelRegistry:
    def __init__(self):
        self._models: Dict[str, ModelEntry] = {}
        self._ollama_aliases: Dict[str, str] = {}
        self._lock = asyncio.Lock()
        self._refresh_interval = int(
            os.getenv("LLM_MODEL_REFRESH_INTERVAL_SECONDS", "60")
        )
        self._is_running = False

    def list_models(self) -> List[ModelEntry]:
        return list(self._models.values())

    def get_model(self, model_id: str) -> Optional[ModelEntry]:
        return self._models.get(model_id)

    def register_ollama_alias(self, ollama_name: str, registry_id: str):
        base = ollama_name.split(":")[0]
        self._ollama_aliases[base] = registry_id
        self._ollama_aliases[ollama_name] = registry_id

    def resolve_ollama_alias(self, ollama_name: str) -> Optional[str]:
        base = ollama_name.split(":")[0]
        return self._ollama_aliases.get(base) or self._ollama_aliases.get(ollama_name)

    def get_backends_for_model(self, model_id: str) -> List[str]:
        from app.services.llm_backend_discovery import llm_backend_discovery

        return [
            b.id for b in llm_backend_discovery.list_backends() if model_id in b.models
        ]

    def resolve(
        self, alias: str, tier: Optional[str] = None
    ) -> Optional[ModelResolveResponse]:
        from app.services.llm_backend_discovery import llm_backend_discovery

        entry = self._resolve_alias(alias)
        if entry is None:
            return None

        serving = entry.serving_name or entry.id

        if entry.state not in (ModelState.available, ModelState.deployable):
            return ModelResolveResponse(
                backend_url="",
                model_id=entry.id,
                serving_name=serving,
                model_state=entry.state,
                tier=entry.tier or ModelTier.flexible,
                error=f"Model '{entry.id}' is {entry.state.value}",
            )

        if entry.backend_id and entry.state == ModelState.available:
            backend = llm_backend_discovery.get_backend(entry.backend_id)
            if backend and backend.status == "healthy" and llm_backend_types.get(backend.type):
                resolved_tier = _tier_of(backend.type)
                return ModelResolveResponse(
                    backend_url=backend.url,
                    api_path=backend.api_path,
                    model_id=entry.id,
                    serving_name=served_name(entry, backend.type),
                    model_state=ModelState.available,
                    tier=resolved_tier,
                    anthropic_messages=llm_backend_types.require(backend.type).anthropic_messages,
                    aliases=entry.aliases,
                )

        backends = [
            b for b in llm_backend_discovery.get_backends_serving(entry.id)
            if llm_backend_types.get(b.type)
        ]

        # Backends of the requested tier go first; with no tier requested,
        # performance backends do.
        wanted = ModelTier(tier) if tier in (t.value for t in ModelTier) else ModelTier.performance
        backends = [b for b in backends if _tier_of(b.type) == wanted] or backends

        if not backends:
            installed = [t for t in entry.server_type if llm_backend_types.get(t)]
            if entry.state == ModelState.deployable and installed:
                return ModelResolveResponse(
                    backend_url="",
                    model_id=entry.id,
                    serving_name=serving,
                    model_state=entry.state,
                    tier=_tier_of(installed[0]),
                )
            return ModelResolveResponse(
                backend_url="",
                model_id=entry.id,
                serving_name=serving,
                model_state=entry.state,
                tier=entry.tier or ModelTier.flexible,
                error=f"No healthy backend serving model '{entry.id}'",
            )

        backend = backends[0]
        resolved_tier = _tier_of(backend.type)

        return ModelResolveResponse(
            backend_url=backend.url,
            api_path=backend.api_path,
            model_id=entry.id,
            serving_name=served_name(entry, backend.type),
            model_state=ModelState.available,
            tier=resolved_tier,
            anthropic_messages=llm_backend_types.require(backend.type).anthropic_messages,
            aliases=entry.aliases,
        )

    def resolve_all(self) -> List[ModelResolveResponse]:
        """In-memory dump of every currently-resolvable model -> backend.

        Reuses :meth:`resolve` per model and keeps only the ones that resolved to
        a healthy backend (have a ``backend_url`` and no error). Purely in-memory
        (registry + backend-discovery state) — performs NO Kubernetes/network
        call — so the Go proxy can poll it on a timer and resolve requests from a
        local snapshot instead of calling the control plane per request.
        """
        out: List[ModelResolveResponse] = []
        for model_id in list(self._models.keys()):
            res = self.resolve(model_id)
            if res and not res.error and res.backend_url:
                out.append(res)
        return out

    def _resolve_alias(self, alias: str) -> Optional[ModelEntry]:
        """The model a request names: its id, a catalog alias, its Ollama
        name, its catalog name, or the last part of its id."""
        if alias in self._models:
            return self._models[alias]

        for m in self._models.values():
            if alias in m.aliases:
                return m

        registry_id = self.resolve_ollama_alias(alias)
        if registry_id and registry_id in self._models:
            return self._models[registry_id]

        matches = [m for m in self._models.values() if m.name.lower() == alias.lower()]
        if len(matches) == 1:
            return matches[0]

        matches = [m for m in self._models.values() if m.id.split("/")[-1].lower() == alias.lower()]
        if len(matches) == 1:
            return matches[0]

        return None

    async def refresh(self, fresh: bool = False) -> int:
        """Read the catalogue again; fresh reads it from the metadata repositories, not a cached copy."""
        async with self._lock:
            return await asyncio.to_thread(self._poll_catalog, fresh)

    def _poll_catalog(self, fresh: bool = False) -> int:
        from app.services.models_catalog import catalogue

        catalog = catalogue(fresh)
        mirrored = {entry["id"]: entry["is_downloaded"] for entry in catalog}

        catalog_by_id = {entry["id"]: entry for entry in catalog}
        updated = {}

        for model_id, is_mirrored in mirrored.items():
            if not is_mirrored:
                continue

            entry = catalog_by_id.get(model_id, {})
            existing = self._models.get(model_id)

            if existing and existing.state in (ModelState.available, ModelState.loading, ModelState.unloading):
                initial_state = existing.state
            else:
                initial_state = ModelState.deployable

            size = entry.get("size")

            model = ModelEntry(
                id=model_id,
                name=entry.get("name", model_id),
                server_type=entry.get("server_type", []),
                serving_name=entry.get("serving_name"),
                task=entry.get("task", "text-generation"),
                quantization=entry.get("quantization"),
                size=size,
                description=entry.get("description"),
                context_length=entry.get("context_length"),
                params_b=entry.get("params_b"),
                active_params_b=entry.get("active_params_b"),
                reasoning_format=entry.get("reasoning_format"),
                tool_call_parser=entry.get("tool_call_parser"),
                speculative_config=entry.get("speculative_config"),
                weight_bytes=entry.get("weight_bytes") or (existing.weight_bytes if existing else None),
                calibration=entry.get("calibration"),
                enforce_eager=entry.get("enforce_eager", False),
                publisher=entry.get("publisher"),
                server_args=entry.get("server_args", []),
                tool_use=entry.get("tool_use", False),
                stop_tokens=entry.get("stop_tokens", []),
                license=entry.get("license"),
                gated=entry.get("gated", False),
                capabilities=entry.get("capabilities", []),
                aliases=entry.get("aliases", []),
                default_agent=entry.get("default_agent", False),
                max_output=entry.get("max_output"),
                role=entry.get("role", "primary"),
                is_finetuned=entry.get("is_finetuned", False),
                base_model=entry.get("base_model"),
                base_weight_bytes=entry.get("base_weight_bytes"),
                base_engine_bytes=entry.get("base_engine_bytes"),
                state=initial_state,
                backend_id=existing.backend_id if existing else None,
                tier=existing.tier if existing else None,
                # Why the last load failed stays until the next load or unload sets it.
                last_error=existing.last_error if existing else None,
            )
            # The load deadline and the availability grace period run across
            # refreshes; a new entry without them would restart both each time.
            if existing:
                model._loading_since = getattr(existing, "_loading_since", None)
                model._last_available_at = getattr(existing, "_last_available_at", None)
                model._unloaded_from = getattr(existing, "_unloaded_from", None)
            updated[model_id] = model

        catalog_serving = set()
        for model in updated.values():
            for stype in model.server_type:
                catalog_serving.add(f"{stype}:{served_name(model, stype)}")

        for model_id, existing in self._models.items():
            if model_id not in updated and existing.state in (ModelState.available, ModelState.loading):
                covered = any(
                    f"{stype}:{served_name(existing, stype)}" in catalog_serving
                    for stype in existing.server_type
                )
                if not covered:
                    updated[model_id] = existing

        self._models = updated

        ollama_types = {b.type for b in llm_backend_types.list() if b.driver == DRIVER_OLLAMA}
        for model_id, model in updated.items():
            if model.serving_name and ollama_types.intersection(model.server_type):
                self.register_ollama_alias(model.serving_name, model_id)

        logger.debug(f"Model registry refreshed: {len(updated)} models mirrored to MLflow")
        return len(updated)

    def update_model_state(
        self, model_id: str, state: ModelState, backend_id: Optional[str] = None,
        error: Optional[str] = None,
    ):
        if model_id in self._models:
            # A load's time counts from when it starts: a stamp left by an earlier load, which ended available, would
            # time the next one out at once
            if self._models[model_id].state != state:
                self._models[model_id]._loading_since = None
            self._models[model_id].state = state
            if backend_id is not None:
                self._models[model_id].backend_id = backend_id
            self._models[model_id].last_error = error

    def set_weight_bytes(self, model_id: str, weight_bytes: int):
        """Cache the measured on-disk checkpoint size on the registry entry.

        Survives until the next catalog refresh; the catalog `weight_bytes`
        (when present) re-seeds it, so a measured value persists across refresh
        only if also written to the catalog. Measuring is cheap and idempotent.
        """
        if model_id in self._models and weight_bytes:
            self._models[model_id].weight_bytes = weight_bytes

    async def start_polling(self):
        if self._is_running:
            return
        self._is_running = True
        logger.info(
            f"Starting LLM model registry polling (interval={self._refresh_interval}s)"
        )

        try:
            await asyncio.to_thread(self._poll_catalog)
        except Exception as e:
            logger.error(f"Model registry poll failed: {e}")

        await asyncio.sleep(2)
        await self._refresh_backends()
        await self._read_node_memory()
        self._reconcile_states()

        while self._is_running:
            try:
                await asyncio.sleep(self._refresh_interval)
                if self._is_running:
                    await asyncio.to_thread(self._poll_catalog)
                    await self._refresh_backends()
                    await self._read_node_memory()
                    self._reconcile_states()
                    await asyncio.to_thread(self._record_memory)
                    await self._start_again()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Model registry poll failed: {e}")

    def _record_memory(self):
        """Keep the largest memory each model served on a pod of its own has taken, from its node's last
        metrics (llm_memory_record)."""
        from app.services.llm_gpu_tracker import llm_gpu_tracker
        from app.services.llm_lifecycle import is_shared_backend_id, parse_backend_id
        from app.services.llm_memory_record import memory_record
        from app.services.llm_pod_manager import llm_pod_manager

        for model_id, entry in list(self._models.items()):
            if entry.state != ModelState.available or not entry.backend_id or is_shared_backend_id(entry.backend_id):
                continue
            backend_type, node = parse_backend_id(entry.backend_id)
            if not node:
                continue
            try:
                uids = llm_pod_manager.running_pod_uids(backend_type, node, model_id)
                readings = [r for r in (llm_gpu_tracker.pod_memory(node, uid) for uid in uids) if r]
                if len(readings) != 1 or "memory_peak_bytes" not in readings[0]:
                    # Not one pod with processes on its GPUs and a known peak: a pod that starts again, or a node
                    # whose metrics do not say
                    continue
                served = llm_pod_manager.served_settings(backend_type, node, model_id)
                memory_record.observe(
                    model_id, backend_type, llm_gpu_tracker.memory_type(node), served["context"],
                    served["tensor_parallel"], served["share"], node,
                    gpu_bytes=int(readings[0]["gpu_memory_mb"] * 1024 * 1024),
                    pod_peak_bytes=readings[0]["memory_peak_bytes"],
                )
            except Exception as e:
                logger.warning(f"The memory of {model_id} on {node} is not measured in this pass: {e}")

    @staticmethod
    async def _read_node_memory():
        """Read each GPU node's metrics, which keep its memory known to the bookings of the pass that follows."""
        from app.services.llm_gpu_tracker import llm_gpu_tracker

        for node in llm_gpu_tracker.node_names():
            await llm_gpu_tracker.fetch_node_metrics(node)

    async def _start_again(self):
        """Start the pods that gave their GPUs up for work of a higher priority, once the Scheduler gives them
        GPUs again. A model on a pod of its own is loading from then, and available when its server answers; the
        models of a pod that serves several are loaded on it again. And keep the hold of each pod that serves
        several models at the memory of the models on it, as they leave."""
        from app.services import gpu_holds
        from app.services.llm_gpu_tracker import llm_gpu_tracker
        from app.services.llm_lifecycle import llm_lifecycle
        from app.services.llm_pod_manager import GpuLimitError, llm_pod_manager

        for started in await asyncio.to_thread(llm_pod_manager.start_again):
            if "model" in started:
                entry = self._models.get(started["model"])
                if entry is not None and entry.state == ModelState.deployable:
                    self.update_model_state(started["model"], ModelState.loading, entry.backend_id)
                continue
            for model_id in started["models"]:
                answer = await llm_lifecycle.load_model(
                    model_id, backend=f"{started['backend_type']}-{started['node']}")
                logger.info(f"Loading {model_id} again on the {started['backend_type']} pod of "
                            f"{started['node']}: {answer.message}")
        try:
            for backend_type, node, hold_id in await asyncio.to_thread(llm_pod_manager.shared_holds):
                backend_id = f"{backend_type}-{node}"
                on_it = sum(a.estimated_memory_gb for a in llm_gpu_tracker._allocations.get(node, [])
                            if a.backend_id == backend_id)
                hold = await gpu_holds.get(hold_id)
                if on_it <= 0 or hold["status"] != "running" or hold["gpu_memory_gb"] is None:
                    continue
                fitted = llm_lifecycle._hold_memory(node, hold["gpus"], on_it)[0]
                # Smaller only: a model's load asks for the larger amount itself, before it loads
                if fitted < hold["gpu_memory_gb"] - 0.05:
                    await gpu_holds.resize(hold_id, fitted)
                    # Its processes keep to the smaller hold too
                    try:
                        await llm_lifecycle.keep_shared_pod_limit(backend_type, node)
                    except GpuLimitError as e:
                        logger.warning(f"The {backend_type} pod on {node}: {e}")
            await asyncio.to_thread(llm_pod_manager.end_orphan_holds)
        except gpu_holds.HoldError as e:
            # Tried again at the next poll
            logger.warning(f"The gateway's holds were not checked: {e}")

    async def _refresh_backends(self):
        """Re-probe the backends before reconciling against them.

        _reconcile_states reads the discovered backend list to decide which
        models are serving. Nothing else refreshes that list on a schedule, so
        without this a loaded model stays 'loading' until someone refreshes the
        registry by hand.
        """
        from app.services.llm_backend_discovery import llm_backend_discovery

        try:
            await llm_backend_discovery.refresh()
        except Exception as e:
            logger.warning(f"Backend discovery refresh failed: {e}")

    def stop(self):
        self._is_running = False

    def _reconcile_states(self):
        from app.services.llm_backend_discovery import llm_backend_discovery
        from app.services.llm_gpu_tracker import llm_gpu_tracker
        from app.services.llm_lifecycle import llm_lifecycle, parse_backend_id
        from app.services.llm_pod_manager import llm_pod_manager

        composite_map: dict[str, tuple[str, str]] = {}
        raw_backend_models: dict[str, str] = {}
        # (backend id, served model name) -> the context the backend serves it with.
        served_context: dict[tuple[str, str], int] = {}
        for backend in llm_backend_discovery.list_backends():
            if backend.status == "healthy":
                for model_name, length in backend.model_context.items():
                    served_context[(backend.id, model_name)] = length
                for model_name in backend.models:
                    raw_backend_models[model_name] = backend.id
                    base = model_name.split(":")[0]
                    key = f"{backend.type}:{base}"
                    if key not in composite_map:
                        composite_map[key] = (model_name, backend.id)

        matched_keys = set()

        for model_id, entry in self._models.items():
            matched_backend_id = None
            matched_name = None

            for stype in entry.server_type:
                name = served_name(entry, stype)
                key = f"{stype}:{name}"
                if key in composite_map:
                    _, matched_backend_id = composite_map[key]
                    matched_name = name
                    matched_keys.add(key)
                    break

            if matched_backend_id:
                entry.served_context_length = served_context.get((matched_backend_id, matched_name))
            else:
                entry.served_context_length = None

            # A model unloaded from a backend, or whose load there was cancelled, is
            # listed by discovery while its pod stops: it is not loaded there again
            # until discovery no longer lists it there
            unloaded_from = getattr(entry, "_unloaded_from", None)
            if unloaded_from is not None:
                if matched_backend_id == unloaded_from and entry.state in (ModelState.deployable,
                                                                           ModelState.loading):
                    continue
                entry._unloaded_from = None

            if matched_backend_id and entry.state in (ModelState.loading, ModelState.deployable):
                entry.state = ModelState.available
                entry.backend_id = matched_backend_id
                entry._loading_since = None
                entry._restarts_at_load = None
                self._note_engine_restarts(model_id, entry)
                self._sync_gpu_allocation(
                    model_id, matched_backend_id,
                    llm_gpu_tracker, llm_lifecycle,
                )
            elif matched_backend_id and entry.state == ModelState.available:
                if entry.backend_id != matched_backend_id:
                    entry.backend_id = matched_backend_id
                entry._last_available_at = None  # Reset grace period timer
                self._sync_gpu_allocation(
                    model_id, matched_backend_id,
                    llm_gpu_tracker, llm_lifecycle,
                )
                self._note_engine_restarts(model_id, entry)
            elif matched_backend_id is None and entry.state == ModelState.available and self._lost_on_shared_pod(entry):
                # The pod that serves several models answers and no longer lists this one: it started again, and
                # a shared pod starts empty. The model is loaded on it again.
                entry._last_available_at = None
                llm_lifecycle.load_again_shared(model_id)
            elif matched_backend_id is None and entry.state == ModelState.available:
                from datetime import datetime, timedelta
                backend_type, node = parse_backend_id(entry.backend_id or "")
                # A backend type no longer installed has no pod to ask or
                # scale; the model is only marked deployable.
                described = llm_backend_types.get(backend_type)
                one_model_pod = described is not None and not described.shared and node
                # A one-model pod whose engine exited (its container started again
                # and is not ready, or crash-looping) no longer serves the model:
                # it is taken down at once, with the pod's reason.
                pod_status, pod_detail = (
                    llm_pod_manager.check_pod_status(backend_type, node, model_id)
                    if one_model_pod else (None, "")
                )
                if pod_status == "failed":
                    self._take_down(model_id, entry, backend_type, node, one_model_pod,
                                    f"The engine stopped on {node}: {pod_detail}")
                    continue
                # Grace period: don't downgrade if model was recently available.
                # This prevents state flapping from transient probe failures.
                last_avail = getattr(entry, '_last_available_at', None)
                if last_avail is None:
                    entry._last_available_at = datetime.utcnow()
                elif datetime.utcnow() - last_avail > timedelta(seconds=120):
                    # Discovery alone does not take a one-model pod down: a pod that
                    # is still ready, or whose state cannot be read, keeps the model
                    # and is checked again after another grace period.
                    if one_model_pod and pod_status in ("ready", "unknown"):
                        entry._last_available_at = None
                        logger.warning(
                            f"Model {model_id} not seen by discovery for 120s, but its pod "
                            f"is {pod_status} {pod_detail}; kept available"
                        )
                        continue
                    self._take_down(
                        model_id, entry, backend_type, node, one_model_pod,
                        f"The engine on {node} did not answer for 120 s and its pod is {pod_status}"
                        if one_model_pod else f"Its backend {entry.backend_id} did not list it for 120 s",
                    )
            elif (
                matched_backend_id is None
                and entry.state == ModelState.loading
            ):
                from datetime import datetime, timedelta

                backend_type, node = parse_backend_id(entry.backend_id or "")
                described = llm_backend_types.get(backend_type) if backend_type else None
                if described is None:
                    entry.state = ModelState.deployable
                    entry.backend_id = None
                    entry._loading_since = None
                    if backend_type:
                        entry.last_error = f"Backend type '{backend_type}' is not installed"
                elif llm_lifecycle.awaits_gpus(model_id):
                    # The load waits for the Scheduler to give its pod GPUs: its Deployment is
                    # made once it has them, and the time to start counts from then. The load
                    # itself ends the wait, with the Scheduler's reason when it is given none.
                    entry._loading_since = None
                else:
                    # Stamp when we first observed this load in flight.
                    if getattr(entry, "_loading_since", None) is None:
                        entry._loading_since = datetime.utcnow()
                    pod_status, pod_detail = (
                        llm_pod_manager.check_pod_status(
                            backend_type, node,
                            None if described.shared else model_id,
                        )
                        if node else ("absent", None)
                    )
                    # A backend whose start window is longer (a server that
                    # copies its model to the node first) is given that window.
                    load_timeout = max(LOAD_TIMEOUT_SECONDS, described.startup_seconds + 60)
                    timed_out = (
                        datetime.utcnow() - entry._loading_since
                        > timedelta(seconds=load_timeout)
                    )
                    # A `failed`/`absent` pod is a confident failure; a pod that is
                    # Ready-but-model-absent past the deadline means the engine
                    # crashed and the wrapper fell back to idle. The long timeout
                    # absorbs transient blips (a serving model would have matched).
                    fail_reason = None
                    if pod_status == "failed":
                        fail_reason = pod_detail or f"Engine failed on {node}"
                    elif pod_status == "absent":
                        fail_reason = f"Deployment disappeared on {node}"
                    elif timed_out:
                        fail_reason = (
                            f"Engine did not become ready within "
                            f"{load_timeout}s on {node}"
                        )
                    if fail_reason:
                        entry.state = ModelState.deployable
                        entry.backend_id = None
                        entry.last_error = fail_reason
                        entry._loading_since = None
                        llm_gpu_tracker.release_allocation(model_id)
                        # Reclaim this model's failed deployment to 0 so it stops
                        # holding a slot/budget. Not a shared backend's pod.
                        if not described.shared and node:
                            llm_pod_manager.scale_to_zero(backend_type, node, model_id)
                        logger.warning(f"Load failed for {model_id}: {fail_reason}")

        # Register unmatched backend models (e.g. manually loaded Ollama models)
        for backend in llm_backend_discovery.list_backends():
            if backend.status != "healthy" or not llm_backend_types.get(backend.type):
                continue
            for model_name in backend.models:
                base = model_name.split(":")[0]
                key = f"{backend.type}:{base}"
                if key in matched_keys:
                    continue
                registry_id = self.resolve_ollama_alias(model_name)
                if registry_id and registry_id in self._models:
                    continue
                if model_name in self._models:
                    continue
                self._models[model_name] = ModelEntry(
                    id=model_name,
                    name=model_name,
                    server_type=[backend.type],
                    serving_name=base,
                    state=ModelState.available,
                    backend_id=backend.id,
                    tier=_tier_of(backend.type),
                )

    @staticmethod
    def _take_down(model_id: str, entry: ModelEntry, backend_type: str, node: Optional[str], one_model_pod: bool,
                   reason: str):
        """A served model whose engine no longer serves it: deployable, with the reason as its last_error, its
        booking released, and its one-model pod scaled to zero (a shared backend's pod hosts other models)."""
        from app.services.llm_gpu_tracker import llm_gpu_tracker
        from app.services.llm_pod_manager import llm_pod_manager

        entry.state = ModelState.deployable
        entry.backend_id = None
        entry.last_error = reason
        entry._last_available_at = None
        llm_gpu_tracker.release_allocation(model_id)
        if one_model_pod:
            llm_pod_manager.scale_to_zero(backend_type, node, model_id)
        logger.warning(f"Model {model_id} taken down: {reason}")

    @staticmethod
    def _note_engine_restarts(model_id: str, entry: ModelEntry):
        """A served model's one-model pod whose engine stopped and was started again since the model became
        available says so in last_error: it serves again, and the cause may stop it again."""
        from app.services.llm_lifecycle import parse_backend_id
        from app.services.llm_pod_manager import llm_pod_manager

        backend_type, node = parse_backend_id(entry.backend_id or "")
        described = llm_backend_types.get(backend_type)
        if described is None or described.shared or not node:
            return
        count, detail = llm_pod_manager.engine_restarts(backend_type, node, model_id)
        if count is None:
            return
        if getattr(entry, "_restarts_at_load", None) is None:
            entry._restarts_at_load = count
            return
        since = count - entry._restarts_at_load
        if since > 0:
            entry.last_error = (f"The engine stopped and its pod started it again, {since} time(s) since the model "
                                f"became available; the last {detail}")

    @staticmethod
    def _lost_on_shared_pod(entry: ModelEntry) -> bool:
        """The model's backend is a node's pod that serves several models through its own routes, and discovery
        finds that pod healthy without the model."""
        from app.services.llm_backend_discovery import llm_backend_discovery
        from app.services.llm_backend_types import DRIVER_SHARED_POD
        from app.services.llm_lifecycle import parse_backend_id

        if not entry.backend_id:
            return False
        backend_type, _ = parse_backend_id(entry.backend_id)
        described = llm_backend_types.get(backend_type)
        if described is None or described.driver != DRIVER_SHARED_POD:
            return False
        backend = llm_backend_discovery.get_backend(entry.backend_id)
        return backend is not None and backend.status == "healthy" and entry.id not in backend.models

    def _sync_gpu_allocation(self, model_id, backend_id, gpu_tracker, lifecycle):
        from app.services.llm_lifecycle import is_shared_backend_id, parse_backend_id
        existing = gpu_tracker.get_eviction_candidates()
        if any(a.model_id == model_id for a in existing):
            return
        entry = self._models.get(model_id)
        estimated = lifecycle.planned_memory_gb(model_id)
        backend_type, node_name = parse_backend_id(backend_id)
        slots = 1
        if node_name and is_shared_backend_id(backend_id) and estimated is None and entry is not None:
            # A model on a node's shared pod that this process did not load (the gateway started again since):
            # booked as its load books it, or the pod's hold would shrink to the parts' own weights at the next load
            from app.services import gpu_holds

            try:
                estimated, slots = lifecycle.booked_shared(entry, backend_type, node_name)
            except (ValueError, gpu_holds.HoldError) as e:
                logger.error(f"{model_id} on {backend_id} cannot be booked: {e}")
                return
        if node_name and not is_shared_backend_id(backend_id):
            from app.services.llm_pod_manager import llm_pod_manager
            slots = llm_pod_manager.gpu_slots_of(backend_type, node_name, model_id)
            if estimated is None:
                # A pod this process did not load (the gateway started again since): booked for the context it
                # serves, not the model's longest
                served = llm_pod_manager.served_settings(backend_type, node_name, model_id)
                if served.get("booked_gb") is not None:
                    # The load set the memory it takes (memory_gb)
                    gpu_tracker.record_allocation(model_id, backend_id, served["booked_gb"],
                                                  node_name=node_name, slots=slots)
                    return
                engine_gb = None
                if served["share"] is not None and llm_backend_types.require(backend_type).gpu_memory_share:
                    engine_gb = gpu_tracker.engine_memory_gb(node_name, served["share"], served["tensor_parallel"])
                    if engine_gb is None:
                        # The node's memory is known once its metrics are read; the next pass books the model
                        logger.info(f"{model_id} is booked once the metrics of {node_name} are read")
                        return
                estimated = lifecycle.booked_memory_gb(
                    entry, served["context"], node_name, engine_gb, backend_type
                )
        if estimated is None:
            if entry is None:
                logger.error(f"{model_id} is served on {backend_id} but is not in the catalogue, so it cannot be booked")
                return
            estimated = lifecycle._estimate_memory(entry)
        gpu_tracker.record_allocation(model_id, backend_id, estimated, node_name=node_name, slots=slots)


llm_model_registry = LLMModelRegistry()
