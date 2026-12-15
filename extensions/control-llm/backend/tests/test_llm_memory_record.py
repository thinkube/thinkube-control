#!/usr/bin/env python3

# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: MIT

"""The memory a served model really took is kept per load setting, and a later load with that setting is planned
from it when it is more than the estimate."""

from types import SimpleNamespace

import pytest

from app.services import llm_memory_record
from app.services.llm_lifecycle import LLMLifecycleManager
from app.services.llm_memory_record import GIB, MemoryRecord

MODEL = "pfnet/plamo-3-nict-8b-translate"


@pytest.fixture
def record(monkeypatch):
    stored = []
    monkeypatch.setattr(MemoryRecord, "_store", staticmethod(lambda key, measured: stored.append((key, measured))))
    r = MemoryRecord()
    r.stored = stored
    return r


def observe(record, gpu_gib, peak_gib, context=16384):
    return record.observe(MODEL, "llama-cpp", "discrete", context, 1, None, "tkamd2",
                          gpu_bytes=int(gpu_gib * GIB), pod_peak_bytes=int(peak_gib * GIB))


def test_the_largest_reading_of_each_figure_is_kept(record):
    assert observe(record, 6.0, 9.0)
    assert not observe(record, 5.5, 8.0)
    assert observe(record, 5.0, 12.0)
    kept = record.measured(MODEL, "llama-cpp", "discrete", 16384)
    assert (kept.gpu_bytes, kept.pod_peak_bytes) == (int(6.0 * GIB), int(12.0 * GIB))
    assert len(record.stored) == 2


def test_a_reading_is_kept_for_its_context_only(record):
    observe(record, 6.0, 9.0, context=16384)
    assert record.measured(MODEL, "llama-cpp", "discrete", 32768) is None
    assert record.measured(MODEL, "llama-cpp", "uma", 16384) is None


def test_on_unified_memory_the_node_gives_the_gpu_memory_and_the_pods_peak():
    measured = llm_memory_record.Measured(int(6 * GIB), int(9 * GIB), 1, None, "tkspark")
    assert measured.node_gb("uma") == 15.0
    assert measured.node_gb("discrete") == 6.0
    assert measured.pod_peak_gb == 9.0


def test_a_load_with_a_measured_setting_is_planned_from_it_when_it_is_more_than_the_estimate(monkeypatch, record):
    import app.services.llm_gpu_tracker as trk

    monkeypatch.setattr(trk, "llm_gpu_tracker", SimpleNamespace(memory_type=lambda node: "discrete"))
    monkeypatch.setattr(llm_memory_record, "memory_record", record)
    observe(record, 6.5, 11.0)
    manager = LLMLifecycleManager()
    entry = SimpleNamespace(id=MODEL, calibration=None)
    monkeypatch.setattr(manager, "_estimate_memory", lambda e, context=None, **k: 5.0)
    assert manager._memory_plan(entry, 16384, "tkamd2", "llama-cpp") == (None, 6.5)
    # Another context, or no backend type, keeps the estimate
    assert manager._memory_plan(entry, 32768, "tkamd2", "llama-cpp") == (None, 5.0)
    assert manager._memory_plan(entry, 16384, "tkamd2") == (None, 5.0)


def test_a_measurement_below_the_estimate_does_not_lower_the_plan(monkeypatch, record):
    import app.services.llm_gpu_tracker as trk

    # A server that loads its model at its first request, measured while idle
    monkeypatch.setattr(trk, "llm_gpu_tracker", SimpleNamespace(memory_type=lambda node: "discrete"))
    monkeypatch.setattr(llm_memory_record, "memory_record", record)
    observe(record, 0.25, 1.0)
    manager = LLMLifecycleManager()
    entry = SimpleNamespace(id=MODEL, calibration=None)
    monkeypatch.setattr(manager, "_estimate_memory", lambda e, context=None, **k: 3.4)
    assert manager._memory_plan(entry, 16384, "tkamd2", "llama-cpp") == (None, 3.4)


def test_the_registry_keeps_what_a_served_pod_takes(monkeypatch, record):
    import app.services.llm_gpu_tracker as trk
    import app.services.llm_pod_manager as pods
    from app.api.llm.schemas import ModelState
    from app.services.llm_model_registry import LLMModelRegistry

    monkeypatch.setattr(llm_memory_record, "memory_record", record)
    readings = {"uid-1": {"gpu_memory_mb": 6144.0, "gpus": ["GPU-a"], "memory_peak_bytes": int(9 * GIB)}}
    monkeypatch.setattr(trk, "llm_gpu_tracker", SimpleNamespace(
        pod_memory=lambda node, uid: readings.get(uid), memory_type=lambda node: "discrete"))
    uids = ["uid-1"]
    monkeypatch.setattr(pods, "llm_pod_manager", SimpleNamespace(
        running_pod_uids=lambda t, n, m: uids,
        served_settings=lambda t, n, m: {"context": 16384, "share": None, "tensor_parallel": 1}))
    registry = LLMModelRegistry.__new__(LLMModelRegistry)
    registry._models = {MODEL: SimpleNamespace(state=ModelState.available, backend_id=f"vllm-tkamd2/{MODEL}")}

    registry._record_memory()
    kept = record.measured(MODEL, "vllm", "discrete", 16384)
    assert (kept.gpu_bytes, kept.pod_peak_bytes, kept.node) == (6 * GIB, 9 * GIB, "tkamd2")

    # A pod that starts again has two pods for a moment: neither is measured
    uids.append("uid-2")
    readings["uid-2"] = {"gpu_memory_mb": 99999.0, "memory_peak_bytes": int(99 * GIB)}
    registry._record_memory()
    assert record.measured(MODEL, "vllm", "discrete", 16384).gpu_bytes == 6 * GIB
