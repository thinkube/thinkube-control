# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: MIT

import logging
import math
import os
import time
from typing import Dict, List, Optional, Tuple

import httpx

from app.api.llm.schemas import (
    GPUAllocation,
    GPUMetricEntry,
    GPUNode,
    GPUStatusResponse,
)

logger = logging.getLogger(__name__)

NODE_METRICS_PORT = 9100
NODE_METRICS_NAMESPACE = "thinkube-control"

NODE_ROLE_LABEL = "thinkube.io/node-role"  # "platform-shared" | "ai-dedicated"

# UMA nodes (DGX Spark): GPU memory IS host RAM, so the AI budget is a fixed
# ceiling that leaves the rest for the OS/kernel/platform — never the whole
# device. Default 96 GB on a 128 GB Spark (≈32 GB reserved for the system).
UMA_AI_BUDGET_GB = float(os.getenv("LLM_UMA_AI_BUDGET_GB", "96"))
# A dedicated-ai UMA node has no platform stack co-resident, so AI may use almost
# the whole device — leave only OS/kernel headroom.
UMA_AI_BUDGET_DEDICATED_GB = float(os.getenv("LLM_UMA_AI_BUDGET_DEDICATED_GB", "112"))

# Non-weight working set the budget must reserve ON TOP of the weights, inside
# the gpu_memory_utilization budget: framework/activation overhead (~6 GB
# measured on GB10 with --enforce-eager) PLUS a usable KV cache. The util floor
# guarantees the budget covers weights + this headroom, so a small context
# (tiny single-sequence KV estimate) can never drive util so low that vLLM has
# no memory left for KV blocks and crashloops on "No available memory for the
# cache blocks". 24 GiB ≈ ~6 GiB overhead + ~18 GiB KV working set, which on a
# 122 GiB UMA node with ~24.5 GiB weights floors util at ~0.40.
FRAMEWORK_OVERHEAD_GB = float(os.getenv("LLM_FRAMEWORK_OVERHEAD_GB", "24"))

# The same floor on a discrete GPU, where the budget is a share of one card's
# VRAM. vLLM refuses to start when the card has less free memory than
# util × VRAM, so a floor of 24 GiB above the weights would ask for 95% of a
# 24 GiB card and fail beside any other model on it. 4 GiB covers activations,
# CUDA graphs and a minimum KV cache for the default context.
DISCRETE_FRAMEWORK_OVERHEAD_GB = float(os.getenv("LLM_DISCRETE_FRAMEWORK_OVERHEAD_GB", "4"))


# The overhead vLLM measures at start changed by up to 2.2 GiB between two
# starts of the same model and share on the DGX Spark (unified memory, where
# other processes' memory changes count as vLLM's own).
CALIBRATED_MARGIN_GB = 2.5


def _share_util(share_gb: float, capacity_gb: float) -> float:
    """vLLM's --gpu-memory-utilization for a measured share, rounded up to 0.01.

    A share the capacity cannot hold is refused, not trimmed: vLLM would start
    with less KV cache than the context needs.
    """
    if capacity_gb <= 0:
        raise ValueError("the node's memory capacity is unknown; a calibrated load cannot be sized")
    util = math.ceil(share_gb / capacity_gb * 100) / 100
    if util > 0.95:
        raise ValueError(
            f"the model needs {share_gb:.1f} GiB of vLLM memory, more than 95% of {capacity_gb:.1f} GiB"
        )
    return util


def _floored_util(
    util: float, weight_gb: Optional[float], capacity_gb: float,
    overhead_gb: float = FRAMEWORK_OVERHEAD_GB,
) -> float:
    """Raise `util` so its budget covers weights + framework overhead.

    overhead_gb is FRAMEWORK_OVERHEAD_GB on unified memory and
    DISCRETE_FRAMEWORK_OVERHEAD_GB on a discrete GPU. Never lowers util and
    never exceeds 0.95. A no-op when weight_gb/capacity is unknown.
    """
    if not weight_gb or capacity_gb <= 0:
        return util
    min_util = (weight_gb + overhead_gb) / capacity_gb
    return min(max(util, min_util), 0.95)


# The share of a GPU's memory the Scheduler keeps free (its placement's MARGIN)
GPU_MARGIN = 0.05


def _measured_room_gb(metrics: dict, arch: str, ai_budget: float, booked_gb: float) -> float:
    """The memory a further model has room in on a node, from what the node reports in use. On GPUs with memory
    of their own: each GPU's memory less what it uses and the share the Scheduler keeps free, summed. On a GPU
    that takes the system's memory: the node's available memory, within the AI budget less what the gateway
    booked there."""
    if arch == "uma":
        return round(max(min(metrics.get("gpu_allocatable_bytes", 0) / (1024**3), ai_budget - booked_gb), 0.0), 1)
    free_mb = sum(max(g["memory_total_mb"] * (1 - GPU_MARGIN) - g["memory_used_mb"], 0.0)
                  for g in metrics.get("gpus", []))
    return round(free_mb / 1024.0, 1)


def _reserved_gb(allocs) -> float:
    """Memory reserved up front on a node. One-model backends reserve per
    model; a shared backend (Ollama) manages its models' memory itself
    (keep_alive), so it isn't summed here.
    """
    from app.services.llm_lifecycle import is_shared_backend_id

    return sum(
        a.estimated_memory_gb
        for a in allocs
        if not is_shared_backend_id(a.backend_id)
    )


class LLMGPUTracker:
    def __init__(self):
        self._memory_threshold = float(
            os.getenv("LLM_GPU_MEMORY_THRESHOLD", "0.85")
        )
        self._gpu_nodes: Dict[str, GPUNode] = {}
        self._allocations: Dict[str, List[GPUAllocation]] = {}
        self._node_pod_ips: Dict[str, str] = {}
        self._pod_ips_discovered = False
        self._last_node_discovery = 0.0
        # Per node, the memory its metrics last reported, in GiB: "uma" (the node's whole memory) or "per_gpu"
        self._measured_memory: Dict[str, Dict[str, float]] = {}
        # Each node's GPU pods from its last metrics: uid -> gpu_memory_mb, memory_peak_bytes, ...
        self._pod_memory: Dict[str, Dict[str, dict]] = {}
        self._discover_gpu_nodes()

    def refresh_nodes(self) -> int:
        """Re-discover GPU nodes (e.g. after a node is added to the cluster).

        Merge-safe: existing allocations are preserved, new nodes are added,
        and nodes that no longer exist are dropped. Returns the node count.
        """
        self._discover_gpu_nodes()
        return len(self._gpu_nodes)

    def _discover_gpu_nodes(self):
        try:
            from kubernetes import client, config as k8s_config

            try:
                k8s_config.load_incluster_config()
            except k8s_config.ConfigException:
                k8s_config.load_kube_config()

            v1 = client.CoreV1Api()
            nodes = v1.list_node()

            discovered = set()
            for node in nodes.items:
                # A GPU node is one whose GPUs GPU feature discovery counts. Kubernetes hands out none: the
                # Scheduler gives each GPU by its id, so whether one is free is the Scheduler's to say at a load.
                labels = node.metadata.labels or {}
                gpu_count = int(labels.get("nvidia.com/gpu.count", "0"))
                if gpu_count == 0:
                    continue

                name = node.metadata.name
                product = labels.get("nvidia.com/gpu.product", "")
                family = labels.get("nvidia.com/gpu.family", "")
                gpu_replicas = int(labels.get("nvidia.com/gpu.replicas", "1"))
                gpu_memory_mb = labels.get("nvidia.com/gpu.memory", "")
                sharing = labels.get("nvidia.com/gpu.sharing-strategy", "none")
                cc_major = labels.get("nvidia.com/gpu.compute.major")
                cc_minor = labels.get("nvidia.com/gpu.compute.minor")
                compute_capability = f"{cc_major}.{cc_minor}" if cc_major and cc_minor else None

                if gpu_memory_mb and gpu_memory_mb != "0":
                    per_gpu_memory = float(gpu_memory_mb) / 1024.0
                else:
                    per_gpu_memory = 0.0

                total_memory = per_gpu_memory * gpu_count

                role = labels.get(NODE_ROLE_LABEL, "platform-shared")
                fam_l = (family or "").lower()
                prod_l = (product or "").lower()
                arch = (
                    "uma"
                    if ("blackwell" in fam_l or "gb10" in prod_l or "dgx" in prod_l)
                    else "discrete"
                )

                discovered.add(name)
                is_new = name not in self._gpu_nodes
                self._gpu_nodes[name] = GPUNode(
                    name=name,
                    gpu_product=product or None,
                    gpu_family=family or None,
                    gpu_count=gpu_count,
                    gpu_replicas=gpu_replicas,
                    total_slots=gpu_count,
                    available_slots=gpu_count,
                    total_memory_gb=total_memory,
                    per_gpu_memory_gb=per_gpu_memory,
                    per_gpu_vram_gb=per_gpu_memory,
                    arch=arch,
                    role=role,
                    compute_capability=compute_capability,
                    used_memory_gb=0.0,
                    shared_memory=(sharing == "time-slicing"),
                    allocations=[],
                )
                # Preserve existing allocations across re-discovery.
                self._allocations.setdefault(name, [])
                if is_new:
                    logger.info(
                        f"GPU node discovered: {name} — {product} "
                        f"({gpu_count}x)"
                    )

            # Drop nodes that no longer exist in the cluster.
            for gone in set(self._gpu_nodes) - discovered:
                self._gpu_nodes.pop(gone, None)
                self._allocations.pop(gone, None)
                logger.info(f"GPU node removed (no longer in cluster): {gone}")

        except Exception as e:
            logger.error(f"GPU node discovery failed: {e}")
        finally:
            self._last_node_discovery = time.monotonic()

    async def _ensure_pod_ips(self, node_name: Optional[str] = None):
        if not self._pod_ips_discovered:
            self._discover_node_metrics_pods()
        elif node_name and node_name not in self._node_pod_ips:
            # Re-discover if a specific node is missing (added after startup)
            self._discover_node_metrics_pods()

    def _discover_node_metrics_pods(self):
        try:
            from kubernetes import client, config as k8s_config

            try:
                k8s_config.load_incluster_config()
            except k8s_config.ConfigException:
                k8s_config.load_kube_config()

            v1 = client.CoreV1Api()
            pods = v1.list_namespaced_pod(
                NODE_METRICS_NAMESPACE,
                label_selector="app=node-metrics",
            )
            for pod in pods.items:
                if (
                    pod.status.phase == "Running"
                    and pod.status.pod_ip
                    and pod.spec.node_name
                ):
                    self._node_pod_ips[pod.spec.node_name] = pod.status.pod_ip
                    logger.info(
                        f"Node-metrics pod: {pod.spec.node_name} -> {pod.status.pod_ip}"
                    )
            self._pod_ips_discovered = True
        except Exception as e:
            logger.warning(f"Failed to discover node-metrics pods: {e}")

    async def fetch_node_metrics(self, node_name: str) -> Optional[dict]:
        """Read a node's metrics, re-resolving the pod IP if the cached one fails.

        A node-metrics pod gets a new IP whenever it is recreated — a node
        reboot, an eviction, a rescheduling. The cached IP then points at
        nothing, and since an unreachable node is treated as unmeasurable, the
        node stays unschedulable for models. One retry against a freshly
        discovered IP keeps that outage as short as the pod's own restart.
        """
        await self._ensure_pod_ips(node_name)

        for attempt in (1, 2):
            pod_ip = self._node_pod_ips.get(node_name)
            if not pod_ip:
                return None
            try:
                async with httpx.AsyncClient(timeout=5.0) as client:
                    resp = await client.get(
                        f"http://{pod_ip}:{NODE_METRICS_PORT}/metrics"
                    )
                    resp.raise_for_status()
                    metrics = resp.json()
                if metrics.get("gpu_error"):
                    logger.warning(f"GPU metrics unavailable on {node_name}: {metrics['gpu_error']}")
                    return None
                self._measured_memory[node_name] = {
                    "uma": metrics.get("memory_total_bytes", 0) / (1024**3),
                    "per_gpu": max((g["memory_total_mb"] for g in metrics.get("gpus", [])), default=0) / 1024.0,
                }
                if metrics.get("pods_error"):
                    logger.warning(f"The GPU memory of each pod on {node_name} is unknown: {metrics['pods_error']}")
                self._pod_memory[node_name] = metrics.get("pods") or {}
                return metrics
            except Exception as e:
                if attempt == 1:
                    logger.info(
                        f"Metrics fetch failed for {node_name} ({pod_ip}); "
                        f"re-discovering node-metrics pods: {e}"
                    )
                    self._discover_node_metrics_pods()
                    if self._node_pod_ips.get(node_name) == pod_ip:
                        # Same IP came back — the pod is genuinely unhealthy,
                        # so a second identical request would tell us nothing.
                        logger.warning(
                            f"Failed to fetch metrics from {node_name} ({pod_ip}): {e}"
                        )
                        return None
                    continue
                logger.warning(
                    f"Failed to fetch metrics from {node_name} ({pod_ip}): {e}"
                )
                return None
        return None

    def list_nodes(self) -> List[GPUNode]:
        return list(self._gpu_nodes.values())

    def get_node(self, node_name: str) -> Optional[GPUNode]:
        return self._gpu_nodes.get(node_name)

    def node_names(self) -> List[str]:
        return sorted(self._gpu_nodes)

    def is_uma(self, node_name: str) -> bool:
        """Whether the node's GPU takes its memory from the system's, by the rule memory_type and the sizing use;
        False for a node that is not a known GPU node."""
        node = self._gpu_nodes.get(node_name)
        return bool(node) and (node.is_uma or node.arch == "uma")

    def pod_memory(self, node_name: str, pod_uid: str) -> Optional[dict]:
        """A pod's GPU memory (gpu_memory_mb) and memory peak (memory_peak_bytes) from the node's last metrics;
        None when the pod has no process on a GPU there."""
        return self._pod_memory.get(node_name, {}).get(pod_uid)

    def engine_memory_gb(self, node_name: str, share: float, gpus: int) -> Optional[float]:
        """The GPU memory a server given this share of each GPU's memory takes over its GPUs: of the node's whole
        memory on a GPU that takes the system's, of each of its GPUs' memory on GPUs with memory of their own, as
        the node's metrics last reported them. None while no metrics of the node have been read."""
        measured = self._measured_memory.get(node_name)
        if not measured:
            return None
        if self.memory_type(node_name) == "uma":
            return round(share * measured["uma"], 2)
        return round(share * measured["per_gpu"] * gpus, 2)

    def memory_type(self, node_name: str) -> str:
        """"uma" or "discrete", by the rule the sizing uses (_budget_for)."""
        node = self._gpu_nodes.get(node_name)
        if node is None:
            raise ValueError(f"'{node_name}' is not a known GPU node")
        return "uma" if (node.is_uma or node.arch == "uma") else "discrete"

    def _budget_for(
        self, node: GPUNode, total_gb: float, is_uma: bool
    ) -> Tuple[str, float, float]:
        """Return (arch, reserved_gb, ai_budget_gb) for a node.

        UMA: ai_budget is a fixed ceiling (UMA_AI_BUDGET_GB, clamped to the
        node's total) because GPU memory is host RAM — the rest is left for the
        OS/kernel/platform so the node can never be driven into OOM. `reserved`
        is the derived remainder (total − budget), for display only.
        Discrete: ai_budget = Σ per-GPU VRAM (not cgroup-charged), reserved = 0.
        """
        arch = "uma" if (is_uma or node.arch == "uma") else "discrete"
        if arch == "discrete":
            vram_total = (node.per_gpu_vram_gb or 0.0) * max(node.gpu_count, 1)
            ai_budget = vram_total if vram_total > 0 else total_gb
            return arch, 0.0, round(ai_budget, 1)
        cap = (
            UMA_AI_BUDGET_DEDICATED_GB
            if node.role == "ai-dedicated"
            else UMA_AI_BUDGET_GB
        )
        ai_budget = min(total_gb, cap) if total_gb else cap
        reserved = round(max(total_gb - ai_budget, 0.0), 1)
        return arch, reserved, round(ai_budget, 1)

    async def _effective_total_gb(
        self, node: GPUNode, metrics: Optional[dict]
    ) -> Tuple[float, bool]:
        """Best estimate of the node's total GPU memory + whether it's UMA."""
        is_uma = metrics.get("is_uma", node.is_uma) if metrics else node.is_uma
        if metrics:
            if is_uma:
                total = metrics.get("memory_total_bytes", 0) / (1024**3)
            else:
                gpu_mb = metrics.get("gpu_memory_total_mb", 0)
                total = (gpu_mb / 1024.0) if gpu_mb > 0 else (
                    (node.per_gpu_vram_gb or 0.0) * max(node.gpu_count, 1)
                )
        else:
            total = node.total_memory_gb or (
                (node.per_gpu_vram_gb or 0.0) * max(node.gpu_count, 1)
            )
        return round(total or 0.0, 1), is_uma

    async def plan_sizing(
        self, node_name: str, target_gb: float, gpu_count: int = 1,
        weight_gb: Optional[float] = None, share_gb: Optional[float] = None,
        estimate_binds: bool = True, takes_share: bool = False,
        host_cache_gb: float = 0.0, pod_peak_gb: Optional[float] = None,
        utilization: Optional[float] = None, pod_mem_gb: Optional[int] = None,
    ) -> dict:
        """Translate a model footprint into arch-correct vLLM/pod knobs.

        Returns a dict with arch, total_gb, ai_budget_gb, gpu_memory_utilization,
        engine_gb, pod_mem_limit_gb, tensor_parallel_size, fits, reason. The gateway plans
        strictly within ai_budget — fits is False when the footprint (+ margin)
        exceeds it.

        share_gb, from a model's calibration, is the memory vLLM itself needs;
        target_gb is then what the load takes from the node. vLLM gets the
        share plus the margin, rounded up, and the node books target plus the
        margin. The margin covers how much the overhead vLLM measures at start
        changes from one start to the next.

        estimate_binds=False, for a load whose GPUs the caller chose on a node
        of discrete GPUs: the estimate does not refuse it, and the engine,
        given the GPUs' memory up to the usual share, fails by itself when the
        model does not fit; the node's GPUs still bind. Whether they are free is the Scheduler's to say.
        estimate_fits says what the estimate alone decides.

        takes_share, for a server that takes its gpu_memory_utilization share
        whatever the model needs (gpu_memory_share): the load fits when the
        node has room for that share, when it is larger than target_gb.

        host_cache_gb, host memory the server keeps besides its model
        (host_cache_gib): the pod's memory limit holds it. On unified memory it
        is node memory, and the caller counts it in target_gb.

        pod_peak_gb, the peak of the pod's memory when the model was served with
        this setting before (llm_memory_record): the pod's limit holds it, with
        a fifth more.

        utilization and pod_mem_gb, a load's own engine share and pod memory
        limit (ModelLoadRequest): they replace the planned ones. The load still
        fits within the node's AI budget and the namespace quota.
        """
        node = self._gpu_nodes.get(node_name)
        if not node:
            return {"fits": False, "reason": f"Node '{node_name}' not found"}

        metrics = await self.fetch_node_metrics(node_name)
        total_gb, is_uma = await self._effective_total_gb(node, metrics)
        arch, reserved, ai_budget = self._budget_for(node, total_gb, is_uma)
        calibrated = share_gb is not None
        margin = CALIBRATED_MARGIN_GB if calibrated else max(4.0, round(0.2 * target_gb, 1))

        # Co-residency: models share the node's memory, so fit against what's LEFT after the models already
        # reserved on this node
        allocs = self._allocations.get(node_name, [])
        reserved_on_node = _reserved_gb(allocs)

        estimate_fits = None
        if arch == "uma":
            # GPU memory == host RAM: util is a fraction of the whole device,
            # and the cgroup/quota must cover target + margin.
            if calibrated and utilization is None:
                try:
                    util = _share_util(share_gb + margin, total_gb)
                except ValueError as e:
                    return {"fits": False, "reason": f"{node_name}: {e}"}
            else:
                util = (
                    min(max(round(target_gb / total_gb, 2), 0.05), 0.95)
                    if total_gb
                    else 0.0
                )
                # Floor so the budget always covers weights + framework overhead —
                # a small context can't drive util below the weight footprint.
                util = round(_floored_util(util, weight_gb, total_gb), 2)
            if utilization is not None:
                util = utilization
            pod_mem = pod_mem_gb or int(round(max(target_gb, util * total_gb + host_cache_gb) + margin))
            engine_gb = util * total_gb
            tp = 1
            need_gb = max(target_gb, engine_gb) if takes_share else target_gb
            remaining = max(ai_budget - reserved_on_node, 0.0)
            # The memory quota of a GPU component's namespace is at most
            # LLM_UMA_AI_BUDGET_GB (scripts/namespace_quota.py), whatever the
            # node's planning budget; Kubernetes refuses a pod limit above it.
            over_quota = pod_mem > UMA_AI_BUDGET_GB
            fits = (need_gb + margin) <= remaining and not over_quota
        else:
            # Discrete VRAM: util is per-GPU; cgroup only needs host overhead.
            per_vram = node.per_gpu_vram_gb or (total_gb / max(node.gpu_count, 1))
            tp = max(gpu_count, 1)
            if calibrated and utilization is None:
                try:
                    util = _share_util((share_gb + margin) / tp, per_vram)
                except ValueError as e:
                    return {"fits": False, "reason": f"{node_name}: {e}"}
            else:
                per_gpu_target = (target_gb / tp) if tp else target_gb
                util = (
                    min(max(round(per_gpu_target / per_vram, 2), 0.05), 0.95)
                    if per_vram
                    else 0.9
                )
                # Per-GPU floor: the model's weights are split across `tp` GPUs.
                util = round(
                    _floored_util(
                        util, (weight_gb / tp) if weight_gb else None, per_vram,
                        overhead_gb=DISCRETE_FRAMEWORK_OVERHEAD_GB,
                    ),
                    2,
                )
            if utilization is not None:
                util = utilization
            pod_mem = int(round(max(8.0, 0.25 * target_gb + 4.0) + host_cache_gb))
            if pod_peak_gb:
                pod_mem = max(pod_mem, math.ceil(pod_peak_gb * 1.2))
            pod_mem = pod_mem_gb or pod_mem
            engine_gb = util * per_vram * tp
            if tp > node.gpu_count:
                return {"fits": False, "reason": (
                    f"model needs ~{target_gb:.1f} GB, {tp} GPUs of {per_vram:.0f} GB, and "
                    f"{node_name} has {node.gpu_count}"
                )}
            need_gb = max(target_gb, engine_gb) if takes_share else target_gb
            remaining = max((per_vram * tp) - reserved_on_node, 0.0)
            estimate_fits = need_gb <= remaining
            fits = estimate_fits or not estimate_binds

        if fits:
            reason = "ok"
        elif arch == "uma" and over_quota:
            reason = (
                f"the pod would need a {pod_mem} GiB memory limit for ~{target_gb:.1f} GB "
                f"(engine share {util:.2f} of {total_gb:.0f} GB, +~{margin:.0f} GB margin) on "
                f"{node_name}, above the {UMA_AI_BUDGET_GB:.0f} GB namespace quota (LLM_UMA_AI_BUDGET_GB)"
            )
        else:
            reason = (
                f"model needs ~{need_gb:.1f} GB (+~{margin:.0f} GB margin) but "
                f"{node_name} has ~{remaining:.1f} GB free of {ai_budget:.1f} GB "
                f"AI budget ({arch})"
            )

        return {
            "arch": arch,
            "total_gb": total_gb,
            "ai_budget_gb": ai_budget,
            "ai_remaining_gb": round(remaining, 1),
            "reserved_gb": reserved,
            "gpu_memory_utilization": util,
            # The GPU memory, over all its GPUs, of an engine that takes its gpu_memory_utilization share
            "engine_gb": round(engine_gb, 2),
            "pod_mem_limit_gb": pod_mem,
            "tensor_parallel_size": tp,
            "fits": fits,
            "estimate_fits": estimate_fits,
            "reason": reason,
        }

    async def get_status(self) -> GPUStatusResponse:
        # Self-heal: if no GPU nodes are known (e.g. the backend started
        # before any GPU node joined the cluster), retry discovery — throttled
        # so a genuinely GPU-less cluster isn't polled on every request.
        if not self._gpu_nodes and (
            time.monotonic() - self._last_node_discovery
        ) > 30:
            self._discover_gpu_nodes()

        nodes = []
        total_mem = 0.0
        used_mem = 0.0

        for name, node in self._gpu_nodes.items():
            allocs = self._allocations.get(name, [])
            metrics = await self.fetch_node_metrics(name)

            if metrics:
                is_uma = metrics.get("is_uma", False)
                allocatable_bytes = metrics.get("gpu_allocatable_bytes", 0)
                real_available_gb = round(allocatable_bytes / (1024**3), 1)

                if is_uma:
                    real_total_gb = round(
                        metrics.get("memory_total_bytes", 0) / (1024**3), 1
                    )
                else:
                    gpu_total_mb = metrics.get("gpu_memory_total_mb", 0)
                    real_total_gb = (
                        round(gpu_total_mb / 1024.0, 1)
                        if gpu_total_mb > 0
                        else node.total_memory_gb
                    )

                real_used_gb = round(max(real_total_gb - real_available_gb, 0), 1)

                per_gpu = [
                    GPUMetricEntry(**g)
                    for g in metrics.get("gpus", [])
                ]

                arch, reserved, ai_budget = self._budget_for(node, real_total_gb, is_uma)
                updated = node.model_copy(
                    update={
                        "total_memory_gb": real_total_gb,
                        "used_memory_gb": real_used_gb,
                        "is_uma": is_uma,
                        "arch": arch,
                        "platform_reserved_gb": reserved,
                        "ai_budget_gb": ai_budget,
                        "ai_remaining_gb": _measured_room_gb(metrics, arch, ai_budget, _reserved_gb(allocs)),
                        "real_available_gb": real_available_gb,
                        "metrics_available": True,
                        "per_gpu_metrics": per_gpu,
                        "allocations": list(allocs),
                        "available_slots": node.total_slots,
                    }
                )
            else:
                est_used = _reserved_gb(allocs)
                arch, reserved, ai_budget = self._budget_for(
                    node, node.total_memory_gb, node.is_uma
                )
                updated = node.model_copy(
                    update={
                        "used_memory_gb": est_used,
                        "arch": arch,
                        "platform_reserved_gb": reserved,
                        "ai_budget_gb": ai_budget,
                        "ai_remaining_gb": round(max(ai_budget - _reserved_gb(allocs), 0.0), 1),
                        "available_slots": node.total_slots,
                        "allocations": list(allocs),
                        "metrics_available": False,
                    }
                )

            nodes.append(updated)
            total_mem += updated.total_memory_gb
            used_mem += updated.used_memory_gb

        # A node can accept a new model when it has room for one; which GPUs it is given is the Scheduler's to say
        can_accept = any(n.ai_remaining_gb > 4.0 for n in nodes)

        return GPUStatusResponse(
            nodes=nodes,
            total_memory_gb=round(total_mem, 1),
            used_memory_gb=round(used_mem, 1),
            memory_threshold=self._memory_threshold,
            can_accept_new_model=can_accept,
        )

    async def check_can_load(
        self,
        estimated_memory_gb: float,
        node_name: Optional[str] = None,
        slots_needed: int = 1,
        measured: bool = False,
    ) -> Tuple[bool, str]:
        """Whether the node's allocatable memory holds the model. An estimate from the model's size is checked
        against the share the memory threshold leaves; a figure that already holds the model's overhead (a
        calibration measured on the node, or a model on a shared pod, which keeps to it) is checked against the
        whole allocatable memory."""
        if node_name:
            return await self._check_node(node_name, estimated_memory_gb, measured)

        for name in self._gpu_nodes:
            ok, reason = await self._check_node(name, estimated_memory_gb, measured)
            if ok:
                return True, name
        return False, "No GPU node has sufficient resources"

    async def _check_node(
        self, node_name: str, estimated_memory_gb: float, measured: bool = False
    ) -> Tuple[bool, str]:
        node = self._gpu_nodes.get(node_name)
        if not node:
            return False, f"Node '{node_name}' not found"

        metrics = await self.fetch_node_metrics(node_name)
        if metrics is None:
            return False, (
                f"Cannot verify GPU resources on {node_name}: "
                f"metrics unavailable — refusing to load"
            )

        allocatable_bytes = metrics.get("gpu_allocatable_bytes", 0)
        allocatable_gb = allocatable_bytes / (1024**3)
        if measured:
            if estimated_memory_gb > allocatable_gb:
                return False, (
                    f"Insufficient GPU memory on {node_name}: "
                    f"model measured at {estimated_memory_gb:.1f} GB, "
                    f"allocatable {allocatable_gb:.1f} GB"
                )
            return True, "ok"

        usable_gb = allocatable_gb * self._memory_threshold
        if estimated_memory_gb > usable_gb:
            return False, (
                f"Insufficient GPU memory on {node_name}: "
                f"model needs ~{estimated_memory_gb:.1f} GB, "
                f"allocatable {allocatable_gb:.1f} GB "
                f"(usable at {self._memory_threshold * 100:.0f}%: {usable_gb:.1f} GB)"
            )
        return True, "ok"

    def record_allocation(
        self,
        model_id: str,
        backend_id: str,
        estimated_memory_gb: float,
        node_name: Optional[str] = None,
        slots: int = 1,
    ):
        target = node_name or self._pick_default_node()
        if target not in self._allocations:
            self._allocations[target] = []

        self._allocations[target] = [
            a for a in self._allocations[target] if a.model_id != model_id
        ]
        self._allocations[target].append(
            GPUAllocation(
                model_id=model_id,
                backend_id=backend_id,
                node_name=target,
                estimated_memory_gb=estimated_memory_gb,
                slots=slots,
            )
        )
        logger.info(
            f"GPU allocation recorded: {model_id} on {backend_id}@{target} "
            f"({estimated_memory_gb:.1f} GB, {slots} slot(s))"
        )

    def release_allocation(self, model_id: str):
        for name, allocs in self._allocations.items():
            before = len(allocs)
            self._allocations[name] = [a for a in allocs if a.model_id != model_id]
            if len(self._allocations[name]) < before:
                logger.info(f"GPU allocation released: {model_id} from {name}")
                return

    def get_eviction_candidates(self) -> List[GPUAllocation]:
        all_allocs = []
        for allocs in self._allocations.values():
            all_allocs.extend(allocs)
        return sorted(all_allocs, key=lambda a: a.estimated_memory_gb, reverse=True)

    def _pick_default_node(self) -> str:
        if self._gpu_nodes:
            return next(iter(self._gpu_nodes))
        return "unknown"


llm_gpu_tracker = LLMGPUTracker()
