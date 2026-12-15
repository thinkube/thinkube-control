# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: MIT

"""The GPU memory limit of a pod on a hold: what the pod's maker adds to the pod so that its processes keep to the
memory the hold was given.

HAMi-core (github.com/Project-HAMi/HAMi-core), built into this image for each architecture (Containerfile), is
loaded into each process of the pod with LD_PRELOAD. It counts the GPU memory the process allocates through CUDA,
cudaMallocManaged included, and refuses an allocation past CUDA_DEVICE_MEMORY_LIMIT as a smaller GPU would; inside
the pod, CUDA and NVML report the limit as the GPU's memory. Memory the process allocates with malloc and gives the
GPU is not counted: it is the pod's own memory, under the pod's memory limit.

The pod gets the library from an init container of this image, which copies it into an emptyDir the pod's
containers mount at MOUNT_PATH, with SET_TOOL (hami/gpu_limit_set.c): run in the pod with a limit in MiB, it
changes the limit of the pod's processes while they run, for a pod whose hold grows or shrinks with the models it
serves. A hold that takes its GPUs whole (no gpu_memory_gb) gets no limit.
"""

import os
from typing import Optional

LIBRARY = "/opt/hami/libvgpu.so"
SET_TOOL = "/opt/hami/gpu-limit-set"
MOUNT_PATH = "/thinkube-gpu-limit"
NAMESPACE_FILE = "/var/run/secrets/kubernetes.io/serviceaccount/namespace"

_image: Optional[str] = None


def image() -> str:
    """This backend's image, read from its own pod: the image the init container of a limited pod runs."""
    global _image
    if _image is None:
        from kubernetes import client, config

        config.load_incluster_config()
        with open(NAMESPACE_FILE) as f:
            namespace = f.read().strip()
        name = os.environ["HOSTNAME"]
        pod = client.CoreV1Api().read_namespaced_pod(name, namespace)
        _image = next(c.image for c in pod.spec.containers if c.name == "backend")
    return _image


def settings(gpu_memory_gb: Optional[float]) -> Optional[dict]:
    """What a pod on GPUs given with gpu_memory_gb on each adds: an init container (image, command) that copies the
    library into a volume mounted at mount_path, the env of each of its containers, and the command (set) that
    changes the limit while the pod runs. None for whole GPUs."""
    if not gpu_memory_gb:
        return None
    library = f"{MOUNT_PATH}/libvgpu.so"
    cache = f"{MOUNT_PATH}/memory.cache"
    mib = int(gpu_memory_gb * 1024)
    return {
        "image": image(),
        "command": ["cp", LIBRARY, SET_TOOL, f"{MOUNT_PATH}/"],
        "mount_path": MOUNT_PATH,
        # Run in the running pod, it sets this limit for its processes
        "set": [f"{MOUNT_PATH}/gpu-limit-set", cache, str(mib)],
        "env": {
            "LD_PRELOAD": library,
            "CUDA_DEVICE_MEMORY_LIMIT": f"{mib}m",
            # The processes of the pod count their memory together in this file
            "CUDA_DEVICE_MEMORY_SHARED_CACHE": cache,
        },
    }
