# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: MIT

"""The memory a served model really took, measured on its node.

While a model is served on a pod of its own, each pass of the registry reads
the pod's GPU memory (nvidia-smi's memory of its processes) and the peak of
its pod's memory (its cgroup's memory.peak) from node-metrics, and keeps the
largest seen for the model's load setting: the backend type, the node's
memory type and the context. A later load with the same setting is planned
from that figure when it is more than the estimate, and its pod's memory limit
holds the peak.

On a node whose GPU shares the system's memory, the GPU memory of a process
is not counted in its cgroup, so the node memory a load takes is the GPU
memory plus the pod's peak. The peak counts the page cache of the files the
pod read, which the system can take back, so the figure is high rather than
low.
"""

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, Optional, Tuple

from sqlalchemy import BigInteger, Column, DateTime, Float, Integer, String, UniqueConstraint

from app.db.session import Base, get_session_local

logger = logging.getLogger(__name__)

GIB = 1024 ** 3

Key = Tuple[str, str, str, int]  # model id, backend type, memory type, context


class ModelMemory(Base):
    __tablename__ = "model_memory"
    __table_args__ = (UniqueConstraint("model_id", "backend_type", "memory_type", "context"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    model_id = Column(String, nullable=False)
    backend_type = Column(String, nullable=False)
    memory_type = Column(String, nullable=False)
    context = Column(Integer, nullable=False)
    tensor_parallel = Column(Integer, nullable=False)
    share = Column(Float, nullable=True)
    gpu_bytes = Column(BigInteger, nullable=False)
    pod_peak_bytes = Column(BigInteger, nullable=False)
    node = Column(String, nullable=False)
    measured_at = Column(DateTime, nullable=False)


@dataclass(frozen=True)
class Measured:
    gpu_bytes: int
    pod_peak_bytes: int
    tensor_parallel: int
    share: Optional[float]
    node: str

    def node_gb(self, memory_type: str) -> float:
        """The node memory the load takes: on unified memory its GPU memory and its pod's peak, on discrete GPUs
        its GPU memory, over all its GPUs."""
        taken = self.gpu_bytes + (self.pod_peak_bytes if memory_type == "uma" else 0)
        return round(taken / GIB, 2)

    @property
    def pod_peak_gb(self) -> float:
        return round(self.pod_peak_bytes / GIB, 2)


class MemoryRecord:
    def __init__(self):
        self._measured: Dict[Key, Measured] = {}

    def load(self) -> None:
        """Read every measurement from the database."""
        db = get_session_local()()
        try:
            for row in db.query(ModelMemory).all():
                self._measured[(row.model_id, row.backend_type, row.memory_type, row.context)] = Measured(
                    row.gpu_bytes, row.pod_peak_bytes, row.tensor_parallel, row.share, row.node,
                )
        finally:
            db.close()
        logger.info(f"Read the measured memory of {len(self._measured)} model load settings")

    def measured(self, model_id: str, backend_type: str, memory_type: str, context: int) -> Optional[Measured]:
        return self._measured.get((model_id, backend_type, memory_type, context))

    def observe(
        self, model_id: str, backend_type: str, memory_type: str, context: int, tensor_parallel: int,
        share: Optional[float], node: str, gpu_bytes: int, pod_peak_bytes: int,
    ) -> bool:
        """Keep a reading when it is larger than the one kept, in either figure; True when it was kept."""
        key = (model_id, backend_type, memory_type, context)
        kept = self._measured.get(key)
        if kept and gpu_bytes <= kept.gpu_bytes and pod_peak_bytes <= kept.pod_peak_bytes:
            return False
        if kept:
            gpu_bytes, pod_peak_bytes = max(gpu_bytes, kept.gpu_bytes), max(pod_peak_bytes, kept.pod_peak_bytes)
        measured = Measured(gpu_bytes, pod_peak_bytes, tensor_parallel, share, node)
        self._store(key, measured)
        self._measured[key] = measured
        logger.info(f"{model_id} on {backend_type} ({memory_type}, {context} tokens) measured at "
                    f"{gpu_bytes / GIB:.2f} GiB on its GPUs and a {pod_peak_bytes / GIB:.2f} GiB pod peak on {node}")
        return True

    @staticmethod
    def _store(key: Key, measured: Measured) -> None:
        model_id, backend_type, memory_type, context = key
        db = get_session_local()()
        try:
            row = db.query(ModelMemory).filter_by(
                model_id=model_id, backend_type=backend_type, memory_type=memory_type, context=context,
            ).one_or_none()
            if row is None:
                row = ModelMemory(model_id=model_id, backend_type=backend_type, memory_type=memory_type,
                                  context=context)
                db.add(row)
            row.tensor_parallel = measured.tensor_parallel
            row.share = measured.share
            row.gpu_bytes = measured.gpu_bytes
            row.pod_peak_bytes = measured.pod_peak_bytes
            row.node = measured.node
            row.measured_at = datetime.utcnow()
            db.commit()
        finally:
            db.close()


memory_record = MemoryRecord()
