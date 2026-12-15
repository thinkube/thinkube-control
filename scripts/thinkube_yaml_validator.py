# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: Apache-2.0

"""
Validates thinkube.yaml against the v1.0 specification constraints.

Knative services must remain portable to cloud serverless platforms
(AWS Lambda, Cloud Run). Component deployments require a fixed name.
"""

import re
from typing import Any, Dict, List

from manifest_plan import EXTENSION_FILESYSTEMS, EXTENSION_HOME_FOLDERS, PLATFORM_ADDRESSES

# Services that tie a workload to this cluster: storage to a volume that must
# follow the pod, workflows to an Argo controller and a namespace of its own.
# Neither survives the move to a cloud serverless platform.
KNATIVE_FORBIDDEN_SERVICES = ('storage', 'workflows')


def validate_knative_constraints(config: Dict[str, Any]) -> List[str]:
    """Return a list of constraint violations for Knative deployments.

    Returns an empty list for type: app or when no violations are found.
    """
    spec = config.get('spec', {})
    deployment = spec.get('deployment', {})
    if deployment.get('type') != 'knative':
        return []

    errors = []
    containers = spec.get('containers', [])

    if len(containers) > 1:
        errors.append(
            "Knative services support a single container only. "
            "Use type: app for multi-container deployments."
        )

    for c in containers:
        name = c.get('name', 'unnamed')
        if c.get('gpu'):
            errors.append(
                f"Container '{name}': gpu is not allowed in Knative services. "
                "Use type: app for GPU workloads."
            )
        if c.get('mounts'):
            errors.append(
                f"Container '{name}': mounts is not allowed in Knative services. "
                "Knative services must be stateless."
            )
        if c.get('schedule'):
            errors.append(
                f"Container '{name}': schedule is not allowed in Knative services."
            )
        if c.get('migrations'):
            errors.append(
                f"Container '{name}': migrations is not allowed in Knative services."
            )
        if c.get('capabilities'):
            errors.append(
                f"Container '{name}': capabilities is not allowed in Knative services."
            )

    timeout = deployment.get('timeoutSeconds', 300)
    if timeout > 900:
        errors.append(
            f"timeoutSeconds ({timeout}) exceeds the maximum of 900 for Knative services."
        )

    for svc in spec.get('services', []):
        svc_type = svc.split(':')[0]
        if svc_type in KNATIVE_FORBIDDEN_SERVICES:
            errors.append(
                f"Service '{svc}': {svc_type} is not allowed in Knative services. "
                "database, cache, and queue are allowed."
            )

    return errors


def validate_component_constraints(config: Dict[str, Any]) -> List[str]:
    """Return a list of constraint violations for component deployments.

    Components require spec.deployment.name (the fixed deployment name).
    Returns an empty list for other types or when no violations are found.
    """
    spec = config.get('spec', {})
    deployment = spec.get('deployment', {})
    if deployment.get('type') != 'component':
        return []

    errors = []
    name = deployment.get('name')
    if not name:
        errors.append(
            "Component deployments require spec.deployment.name "
            "(the fixed deployment name)."
        )
    elif not re.match(r'^[a-z][a-z0-9-]*$', name):
        errors.append(
            f"spec.deployment.name '{name}' is invalid. "
            "Must be lowercase alphanumeric with hyphens (^[a-z][a-z0-9-]*$)."
        )

    return errors


def validate_replicas(config: Dict[str, Any]) -> List[str]:
    """Return a list of constraint violations for the replicas field.

    - replicas must be a non-negative integer when present
    - replicas is forbidden when type is knative (use minScale/maxScale instead)
    """
    spec = config.get('spec', {})
    deployment = spec.get('deployment', {})
    errors = []

    if 'replicas' in deployment:
        replicas = deployment['replicas']
        if not isinstance(replicas, int) or replicas < 0:
            errors.append(
                f"spec.deployment.replicas must be a non-negative integer, "
                f"got: {replicas}"
            )
        if deployment.get('type') == 'knative':
            errors.append(
                "spec.deployment.replicas is not allowed for Knative services. "
                "Use minScale/maxScale instead."
            )

    return errors


LLM_BACKEND_TIERS = ('performance', 'flexible')


def validate_llm_backend(config: Dict[str, Any]) -> List[str]:
    """Return a list of constraint violations for spec.llm_backend.

    A backend of the LLM gateway is a gateway-managed component: the gateway
    copies the named container's base Deployment for each model it loads and
    reaches the copy on that container's port. The driver is named here and
    checked by the LLM gateway (the extension control-llm), which knows the
    drivers it has: a new driver ships with the gateway, not with Control.
    """
    spec = config.get('spec', {})
    backend = spec.get('llm_backend')
    if backend is None:
        return []

    errors = []
    deployment = spec.get('deployment', {})
    if deployment.get('type') != 'component' or not deployment.get('gateway_managed'):
        errors.append(
            "spec.llm_backend requires spec.deployment.type: component "
            "and spec.deployment.gateway_managed: true."
        )

    backend_type = backend.get('type')
    if not backend_type or not re.match(r'^[a-z][a-z0-9-]*$', str(backend_type)):
        errors.append(
            f"spec.llm_backend.type '{backend_type}' is invalid. "
            "Must be lowercase alphanumeric with hyphens (^[a-z][a-z0-9-]*$)."
        )
    if not backend.get('display_name'):
        errors.append("spec.llm_backend.display_name is required.")
    driver = backend.get('driver')
    if not driver or not re.match(r'^[a-z][a-z0-9-]*$', str(driver)):
        errors.append(
            f"spec.llm_backend.driver '{driver}' is invalid: the name of one of the LLM gateway's drivers, "
            "lowercase alphanumeric with hyphens."
        )
    if backend.get('tier') not in LLM_BACKEND_TIERS:
        errors.append(
            f"spec.llm_backend.tier '{backend.get('tier')}' "
            f"is not one of {', '.join(LLM_BACKEND_TIERS)}."
        )

    for cc in backend.get('gpu_compute_capabilities') or []:
        if not re.match(r'^\d+\.\d+$', str(cc)):
            errors.append(
                f"spec.llm_backend.gpu_compute_capabilities: '{cc}' is not a CUDA compute "
                "capability written as major.minor, such as '12.1'."
            )

    if 'anthropic_messages' in backend and not isinstance(backend['anthropic_messages'], bool):
        errors.append(
            f"spec.llm_backend.anthropic_messages must be true or false, got: {backend['anthropic_messages']}"
        )

    if 'gpu_memory_share' in backend and not isinstance(backend['gpu_memory_share'], bool):
        errors.append(
            f"spec.llm_backend.gpu_memory_share must be true or false, got: {backend['gpu_memory_share']}"
        )

    host_cache = backend.get('host_cache_gib', 0)
    if isinstance(host_cache, bool) or not isinstance(host_cache, int) or host_cache < 0:
        errors.append(
            f"spec.llm_backend.host_cache_gib must be a whole number of GiB, 0 or more, got: {host_cache}"
        )

    container_name = backend.get('container')
    container = next(
        (c for c in spec.get('containers', []) if c.get('name') == container_name), None
    )
    if container is None:
        errors.append(
            f"spec.llm_backend.container '{container_name}' names no container in spec.containers."
        )
    elif not container.get('port'):
        errors.append(
            f"Container '{container_name}' serves the LLM backend and must declare a port."
        )
    return errors


def validate_startup_seconds(config: Dict[str, Any]) -> List[str]:
    """Return a list of constraint violations for containers' startupSeconds.

    startupSeconds is how long a GPU container may take to answer its health
    path when it starts; it sets the startup probe, so it needs both.
    """
    errors = []
    for c in config.get('spec', {}).get('containers', []):
        if 'startupSeconds' not in c:
            continue
        name = c.get('name', 'unnamed')
        value = c['startupSeconds']
        if not isinstance(value, int) or isinstance(value, bool) or value < 10:
            errors.append(f"Container '{name}': startupSeconds must be an integer of at least 10, got: {value}")
        if not c.get('gpu') or not c.get('health'):
            errors.append(
                f"Container '{name}': startupSeconds sets the startup probe of a GPU container; "
                "it needs gpu and health."
            )
    return errors


def validate_node_cache(config: Dict[str, Any]) -> List[str]:
    """Return a list of constraint violations for containers' nodeCache.

    nodeCache mounts a folder on the node's local disk into a GPU container,
    kept across restarts; the path must be absolute.
    """
    errors = []
    for c in config.get('spec', {}).get('containers', []):
        if 'nodeCache' not in c:
            continue
        name = c.get('name', 'unnamed')
        path = c['nodeCache']
        if not isinstance(path, str) or not path.startswith('/') or path.rstrip('/') == '':
            errors.append(f"Container '{name}': nodeCache must be an absolute path below /, got: {path}")
        if not (c.get('gpu') or {}).get('count'):
            errors.append(f"Container '{name}': nodeCache is for a GPU container; it needs gpu.count.")
    return errors


BUILD_SIZES = ('small', 'medium', 'large', 'xlarge')


def validate_build_size(config: Dict[str, Any]) -> List[str]:
    """Return a list of constraint violations for containers' buildSize.

    buildSize names the memory a container's build pod gets; the build
    workflow template maps each value to a limit. An unknown value would
    render into nothing, so it is refused here with the allowed values.
    """
    errors = []
    for c in config.get('spec', {}).get('containers', []):
        if 'buildSize' not in c:
            continue
        if c['buildSize'] not in BUILD_SIZES:
            errors.append(
                f"Container '{c.get('name', 'unnamed')}': buildSize '{c['buildSize']}' "
                f"is not one of {', '.join(BUILD_SIZES)}."
            )
    return errors


TEST_SIZES = ('small', 'medium', 'large', 'xlarge')


def validate_test_size(config: Dict[str, Any]) -> List[str]:
    """Return a list of constraint violations for containers' test.size.

    test.size names the memory and CPU a container's test pod gets; the build
    workflow template maps each value to its resources. An unknown value would
    render into nothing, so it is refused here with the allowed values.
    """
    errors = []
    for c in config.get('spec', {}).get('containers', []):
        test = c.get('test') or {}
        if 'size' not in test:
            continue
        if test['size'] not in TEST_SIZES:
            errors.append(
                f"Container '{c.get('name', 'unnamed')}': test.size '{test['size']}' "
                f"is not one of {', '.join(TEST_SIZES)}."
            )
    return errors


ACCESS_RULE_KEYS = ('apiGroups', 'resources', 'verbs', 'resourceNames')


def validate_route_hosts(config: Dict[str, Any]) -> List[str]:
    """Return a list of constraint violations for routes' host.

    A route is served at the application's own address, <name>.<domain>. A
    route with `host` is served at <host>.<domain> instead: only for an
    extension, and only at a platform address that extension owns
    (PLATFORM_ADDRESSES), so that no deploy takes another's address.
    """
    spec = config.get('spec', {})
    extension = (spec.get('deployment') or {}).get('type') == 'extension'
    name = (config.get('metadata') or {}).get('name')
    errors = []
    for i, route in enumerate(spec.get('routes', []) or []):
        if 'host' not in route:
            continue
        host = route['host']
        where = f"routes[{i}] (path {route.get('path')})"
        if not extension:
            errors.append(f"{where}: host is for deployment type extension only.")
        elif host not in PLATFORM_ADDRESSES:
            errors.append(f"{where}: host {host!r} is not a platform address; those are "
                          f"{', '.join(sorted(PLATFORM_ADDRESSES))}.")
        elif PLATFORM_ADDRESSES[host]['extension'] != name:
            errors.append(f"{where}: {host}.<domain> is {PLATFORM_ADDRESSES[host]['extension']}'s address, "
                          f"not {name}'s.")
    return errors


def validate_extension_access(config: Dict[str, Any]) -> List[str]:
    """Return a list of constraint violations for containers' access and filesystems.

    Both are for an extension, a part of Thinkube Control. `access` lists the
    Kubernetes rules the container's pod gets in every namespace; each rule
    names its API groups, resources and verbs, never "*". `filesystems` lists
    what is mounted at /storage/<name>: a shared file system at its root, or a
    folder of the IDE's home; it cannot be combined with `volume` or `gpu`,
    which mount volumes of their own.
    """
    spec = config.get('spec', {})
    extension = (spec.get('deployment') or {}).get('type') == 'extension'
    errors = []
    for c in spec.get('containers', []) or []:
        name = c.get('name', 'unnamed')
        for field in ('access', 'filesystems'):
            if field in c and not extension:
                errors.append(f"Container '{name}': {field} is for deployment type extension only.")
        if 'access' in c:
            rules = c['access']
            if not isinstance(rules, list) or not rules:
                errors.append(f"Container '{name}': access must list at least one rule.")
                rules = []
            for i, rule in enumerate(rules):
                where = f"Container '{name}': access[{i}]"
                if not isinstance(rule, dict):
                    errors.append(f"{where} must be a mapping with apiGroups, resources and verbs.")
                    continue
                unknown = sorted(set(rule) - set(ACCESS_RULE_KEYS))
                if unknown:
                    errors.append(f"{where} has unknown fields: {', '.join(unknown)}.")
                for key in ('apiGroups', 'resources', 'verbs'):
                    values = rule.get(key)
                    if not isinstance(values, list) or not values or not all(isinstance(v, str) for v in values):
                        errors.append(f"{where}.{key} must be a list of text with at least one entry.")
                    elif '*' in values:
                        errors.append(f"{where}.{key} must name each entry; '*' is not allowed.")
                names = rule.get('resourceNames', [])
                if not isinstance(names, list) or not all(isinstance(v, str) and v for v in names):
                    errors.append(f"{where}.resourceNames must be a list of names.")
        if 'filesystems' in c:
            wanted = c['filesystems']
            if not isinstance(wanted, list) or not wanted:
                errors.append(f"Container '{name}': filesystems must list at least one file system.")
                wanted = []
            for fs in wanted:
                if fs not in EXTENSION_FILESYSTEMS and fs not in EXTENSION_HOME_FOLDERS:
                    errors.append(
                        f"Container '{name}': filesystems names '{fs}', which is not one of "
                        f"{', '.join([*EXTENSION_FILESYSTEMS, *EXTENSION_HOME_FOLDERS])}."
                    )
            if len(set(map(str, wanted))) != len(wanted):
                errors.append(f"Container '{name}': filesystems names a file system twice.")
            if 'volume' in c or c.get('gpu'):
                errors.append(f"Container '{name}': filesystems cannot be combined with volume or gpu.")
    return errors
