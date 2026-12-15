# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: MIT

"""A pod on a hold of part of a GPU's memory is given the GPU memory limit of that part; a hold of whole GPUs
is given none."""

from app.services import gpu_limit

IMAGE = "registry.test.com/library/gpu-limit:hami-f698bbe"


def test_a_hold_of_part_of_a_gpu_gives_its_memory_as_the_limit(monkeypatch):
    monkeypatch.setenv("CONTAINER_REGISTRY", "registry.test.com")
    found = gpu_limit.settings(24.5)
    assert found["image"] == IMAGE
    assert found["command"] == ["cp", "/opt/hami/libvgpu.so", "/opt/hami/gpu-limit-set", "/thinkube-gpu-limit/"]
    assert found["set"] == ["/thinkube-gpu-limit/gpu-limit-set", "/thinkube-gpu-limit/memory.cache",
                            "25088"]
    assert found["mount_path"] == "/thinkube-gpu-limit"
    assert found["env"]["LD_PRELOAD"] == "/thinkube-gpu-limit/libvgpu.so"
    assert found["env"]["CUDA_DEVICE_MEMORY_LIMIT"] == "25088m"
    assert found["env"]["CUDA_DEVICE_MEMORY_SHARED_CACHE"] == "/thinkube-gpu-limit/memory.cache"


def test_a_hold_of_whole_gpus_gives_no_limit():
    assert gpu_limit.settings(None) is None
    assert gpu_limit.settings(0) is None


def test_the_limit_for_a_memory_is_given_before_any_hold(client, monkeypatch):
    """An app's Deployment is written before its hold is asked: its limit is asked by the memory it takes."""
    monkeypatch.setenv("CONTAINER_REGISTRY", "registry.test.com")
    found = client.get("/internal/scheduler/gpu-limit", params={"gpu_memory_gb": 20}).json()["limit"]
    assert found["env"]["CUDA_DEVICE_MEMORY_LIMIT"] == "20480m" and found["image"] == IMAGE
    assert client.get("/internal/scheduler/gpu-limit", params={"gpu_memory_gb": 0}).status_code == 422
