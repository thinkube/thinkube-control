# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: Apache-2.0

"""
Manifest regeneration service.

Regenerates k8s/ manifests for an already-deployed app when its thinkube.yaml changes.
Reuses the same Jinja2 templates and logic as deploy_application.py's generate_k8s_manifests().
"""

import base64
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import sys

import jinja2
import yaml
from kubernetes import client, config
from kubernetes.client.rest import ApiException

sys.path.insert(0, '/home/thinkube/thinkube-control/scripts')
from thinkube_yaml_validator import (
    validate_knative_constraints as _validate_knative_constraints,
    validate_component_constraints as _validate_component_constraints,
    validate_replicas as _validate_replicas,
    validate_build_size as _validate_build_size,
    validate_extension_access as _validate_extension_access,
    validate_route_hosts as _validate_route_hosts,
)
from thinkube_yaml_placeholders import substitute as _substitute_placeholders
from manifest_plan import (
    EXTENSION_ACCESS_MANIFEST as _EXTENSION_ACCESS_MANIFEST,
    EXTENSION_FILESYSTEMS as _EXTENSION_FILESYSTEMS,
    PLATFORM_ADDRESSES as _PLATFORM_ADDRESSES,
    home_folder_vars as _home_folder_vars,
    EXTENSION_NAMESPACE as _EXTENSION_NAMESPACE,
    has_extension_access as _has_extension_access,
    NAMESPACE_RESOURCES as _NAMESPACE_RESOURCES,
    artifact_repository_name as _artifact_repository_name,
    is_extension as _is_extension,
    kustomization_content as _kustomization_content,
    kustomization_resources as _kustomization_resources,
)
from platform_credentials import (
    RETIRED_MANIFESTS as _RETIRED_MANIFESTS,
    PlatformValues as _PlatformValues,
    artifact_secret_name as _artifact_secret_name,
    platform_secrets as _platform_secrets,
)
from manifest_parameters import (
    PARAMETERS_KEY as _PARAMETERS_KEY,
    encode as _encode_parameters,
    declared_parameter_names as _declared_parameter_names,
    recorded_values as _recorded_parameter_values,
)
import spec_env as _spec_env
import gpu_placement as _gpu_placement
import service_config as _service_config
from dependency_resolution import knative_url, knative_view, service_url, service_view
from build_architectures import (
    app_architectures as _app_architectures,
    cluster_architectures as _cluster_architectures,
    declared_architectures as _declared_architectures,
    node_label_architecture as _node_label_architecture,
    render_vars as _architecture_render_vars,
)
from namespace_quota import namespace_quota as _namespace_quota, node_view as _node_view
from app_secrets import (
    declared_secrets as _declared_secrets_of,
    env_from as _env_from,
    refusal as _secrets_refusal,
    secret_data as _secret_data,
    secret_manifest as _secret_manifest,
    secret_resource_name as _secret_resource_name,
)

logger = logging.getLogger(__name__)

# Path to the J2 templates used by the deployment system
# The backend pod mounts the shared home at /home/thinkube, where the
# thinkube-control checkout lives — the same path code-server sees.
TEMPLATES_DIR = Path("/home/thinkube/thinkube-control/templates/k8s")


def _get_k8s_client():
    """Load in-cluster config and return a CoreV1Api client."""
    config.load_incluster_config()
    return client.CoreV1Api()


def _gpu_namespace_quota(has_gpu, containers):
    """(requests.memory, limits.memory, requests.cpu, limits.cpu) for a namespace.

    See scripts/namespace_quota.py.
    """
    nodes = []
    if has_gpu:
        config.load_incluster_config()
        nodes = [
            _node_view(n.metadata.name, n.status.allocatable, n.metadata.labels)
            for n in client.CoreV1Api().list_node().items
        ]
    return _namespace_quota(has_gpu, nodes, os.environ, containers)


def _get_custom_objects_client():
    """Load in-cluster config and return a CustomObjectsApi client."""
    config.load_incluster_config()
    return client.CustomObjectsApi()


class ManifestGenerator:
    """Generates K8s manifests from thinkube.yaml for an existing app."""

    def __init__(self, app_name: str, domain: str):
        self.app_name = app_name
        self.domain = domain
        # An app's namespace is its name; an extension's is Control's, set once thinkube.yaml is read
        self.namespace = app_name
        self.local_repo_path = f"/home/thinkube/apps/{self.app_name}"
        self.thinkube_config = {}
        self.secrets = {}
        self._core_v1 = None
        self._custom_objects = None

    @property
    def core_v1(self):
        if self._core_v1 is None:
            self._core_v1 = _get_k8s_client()
        return self._core_v1

    @property
    def custom_objects(self):
        if self._custom_objects is None:
            self._custom_objects = _get_custom_objects_client()
        return self._custom_objects

    def _read_secret(self, namespace: str, name: str) -> dict:
        """Read a K8s secret."""
        try:
            secret = self.core_v1.read_namespaced_secret(name, namespace)
            return secret.to_dict()
        except ApiException as e:
            raise RuntimeError(f"Failed to read secret {namespace}/{name}: {e.reason}")

    def _decode_secret(self, secret: dict, key: str) -> str:
        """Decode a base64 secret value. The key must be present and non-empty."""
        encoded = (secret.get('data') or {}).get(key)
        if not encoded:
            name = secret.get('metadata', {})
            raise RuntimeError(
                f"Secret {name.get('namespace')}/{name.get('name')} has no value for '{key}'"
            )
        if isinstance(encoded, bytes):
            return encoded.decode('utf-8')
        return base64.b64decode(encoded).decode('utf-8')

    def _fetch_secrets(self):
        """Read the secrets the manifests are rendered with. Each must exist."""
        admin_secret = self._read_secret('thinkube-control', 'admin-credentials')
        self.secrets['admin_username'] = self._decode_secret(admin_secret, 'admin-username')
        self.secrets['admin_password'] = self._decode_secret(admin_secret, 'admin-password')

        # The secret the first deploy reads in scripts/deploy_application.py.
        mlflow_secret = self._read_secret('thinkube-control', 'mlflow-auth-config')
        self.secrets['mlflow_keycloak_token_url'] = self._decode_secret(mlflow_secret, 'keycloak-token-url')
        self.secrets['mlflow_keycloak_client_id'] = self._decode_secret(mlflow_secret, 'client-id')
        self.secrets['mlflow_client_secret'] = self._decode_secret(mlflow_secret, 'client-secret')
        self.secrets['mlflow_username'] = self._decode_secret(mlflow_secret, 'username')
        self.secrets['mlflow_password'] = self._decode_secret(mlflow_secret, 'password')

        seaweedfs_secret = self._read_secret('seaweedfs', 'seaweedfs-s3-credentials')
        self.secrets['seaweedfs_password'] = self._decode_secret(seaweedfs_secret, 'secret_key')
        self.secrets['seaweedfs_access_key'] = self._decode_secret(seaweedfs_secret, 'access_key')
        self.secrets['seaweedfs_endpoint'] = self._decode_secret(seaweedfs_secret, 'endpoint_internal')

    def _apply_platform_credentials(self):
        """Write the database, Experiments, Storage and build credentials as Secrets.

        The manifests in k8s/ name these Secrets and carry no value, so the
        generated files a repository commits hold no credential.
        """
        from app.services.deploy_identity import deploy_api_client

        values = _PlatformValues(
            admin_username=self.secrets['admin_username'],
            admin_password=self.secrets['admin_password'],
            mlflow_keycloak_token_url=self.secrets['mlflow_keycloak_token_url'],
            mlflow_keycloak_client_id=self.secrets['mlflow_keycloak_client_id'],
            mlflow_client_secret=self.secrets['mlflow_client_secret'],
            mlflow_username=self.secrets['mlflow_username'],
            mlflow_password=self.secrets['mlflow_password'],
            seaweedfs_endpoint=self.secrets['seaweedfs_endpoint'],
            seaweedfs_access_key=self.secrets['seaweedfs_access_key'],
            seaweedfs_secret_key=self.secrets['seaweedfs_password'],
        )
        services = self.thinkube_config.get('spec', {}).get('services', []) or []
        writer = client.CoreV1Api(deploy_api_client())
        for body in _platform_secrets(
            self.app_name, self.namespace, values,
            has_database='database' in services, has_workflows='workflows' in services,
            extension=self.is_extension,
        ):
            name, namespace = body['metadata']['name'], body['metadata']['namespace']
            try:
                writer.replace_namespaced_secret(name, namespace, body)
            except ApiException as e:
                if e.status != 404:
                    raise RuntimeError(f"Cannot update Secret {namespace}/{name}: {e.reason}") from e
                writer.create_namespaced_secret(namespace, body)

    def _resolve_dependencies(self):
        """Resolve dependency URLs from the cluster."""
        dependencies = self.thinkube_config.get('spec', {}).get('dependencies', [])
        if not dependencies:
            return

        for dep in dependencies:
            dep_type = dep.get('type')
            if not dep_type:
                raise ValueError(f"Dependency '{dep.get('name')}' has no type; thinkube.yaml requires one.")
            resolved_url = self._find_knative_service_url(dep_type) or self._find_k8s_service_url(dep_type)
            if resolved_url:
                dep['resolved_url'] = resolved_url
            else:
                raise RuntimeError(
                    f"Dependency '{dep.get('name', '')}' (type: {dep_type}) is not deployed."
                )

    def _find_knative_service_url(self, dep_type: str) -> Optional[str]:
        """Find a Knative service URL matching the dependency type."""
        try:
            items = self.custom_objects.list_cluster_custom_object(
                group="serving.knative.dev",
                version="v1",
                plural="services",
            ).get('items', [])
        except ApiException as e:
            # Knative is an optional component. Without it the API has no
            # Knative services resource, so no Knative service can match.
            if e.status == 404:
                return None
            raise RuntimeError(f"Listing Knative services failed: {e.reason}") from e
        return knative_url([knative_view(item) for item in items], dep_type)

    def _find_k8s_service_url(self, dep_type: str) -> Optional[str]:
        """Find a regular K8s service URL matching the dependency type."""
        try:
            svc_list = self.core_v1.list_service_for_all_namespaces()
        except ApiException as e:
            raise RuntimeError(f"Listing services failed: {e.reason}") from e
        return service_url([service_view(s) for s in svc_list.items], dep_type)

    def _place_gpu_containers(self) -> Dict[str, str]:
        """The node of each container whose GPUs the Scheduler gives (scripts/gpu_placement.py): the one its
        Deployment runs on when that node still holds it, else the node with the most GPU memory free for it."""
        held = _gpu_placement.held_containers(self.thinkube_config)
        if not held:
            return {}
        config.load_incluster_config()
        apps = client.AppsV1Api()
        current = {}
        for container in held:
            try:
                found = apps.read_namespaced_deployment(f"{self.app_name}-{container['name']}", self.namespace)
            except ApiException as e:
                if e.status != 404:
                    raise
                found = None
            if _gpu_placement.node_of(found):
                current[container['name']] = _gpu_placement.node_of(found)
        return _gpu_placement.choose(self.thinkube_config, self.app_name, current, _gpu_placement.read_nodes())

    def regenerate(self) -> Dict[str, str]:
        """Regenerate all k8s/ manifests and return them as a dict of {filename: content}.

        Also writes the files to the app's k8s/ directory.
        """
        app_path = Path(self.local_repo_path)
        thinkube_path = app_path / 'thinkube.yaml'

        if not thinkube_path.exists():
            raise FileNotFoundError(f"thinkube.yaml not found at {thinkube_path}")

        # Parse thinkube.yaml
        with open(thinkube_path, 'r') as f:
            self.thinkube_config = _substitute_placeholders(yaml.safe_load(f), self.app_name, self.domain)

        # Inject metadata.name
        if 'metadata' not in self.thinkube_config:
            self.thinkube_config['metadata'] = {}
        self.thinkube_config['metadata']['name'] = self.app_name
        self.is_extension = _is_extension(self.thinkube_config)
        if self.is_extension:
            self.namespace = _EXTENSION_NAMESPACE

        # Validate Knative portability constraints
        violations = _validate_knative_constraints(self.thinkube_config)
        violations.extend(_validate_component_constraints(self.thinkube_config))
        violations.extend(_validate_replicas(self.thinkube_config))
        violations.extend(_validate_build_size(self.thinkube_config))
        violations.extend(_validate_extension_access(self.thinkube_config))
        violations.extend(_validate_route_hosts(self.thinkube_config))
        if violations:
            msg = "thinkube.yaml validation failed:\n" + "\n".join(f"  - {v}" for v in violations)
            raise ValueError(msg)

        # Secrets declared in manifest.yaml, checked against the store by name
        self.declared_secrets = self._declared_secrets(app_path)
        problems = _secrets_refusal(
            self.app_name, self.domain, self.thinkube_config, self.declared_secrets,
            self._present_secret_names(self.declared_secrets),
        )
        if problems:
            raise ValueError("Secrets cannot be delivered:\n" + "\n".join(f"  - {p}" for p in problems))
        self._apply_app_secret()

        # Set replicas default at parse time (not in Jinja2 templates)
        deployment = self.thinkube_config.get('spec', {}).get('deployment', {})
        if 'replicas' not in deployment:
            if 'deployment' not in self.thinkube_config.get('spec', {}):
                self.thinkube_config['spec']['deployment'] = {}
            self.thinkube_config['spec']['deployment']['replicas'] = 1

        # Fetch cluster secrets, and write the ones the manifests name
        self._fetch_secrets()
        self._apply_platform_credentials()

        # Resolve dependencies
        self._resolve_dependencies()

        # The declared parameters, with the values the app was deployed with
        manifest_params = self._read_manifest_params(app_path)
        spec_env = self._read_spec_env()

        # Setup Jinja2
        templates_dir = TEMPLATES_DIR
        if not templates_dir.exists():
            raise FileNotFoundError(f"Templates directory not found: {templates_dir}")

        env = jinja2.Environment(
            loader=jinja2.FileSystemLoader(str(templates_dir)),
            undefined=jinja2.StrictUndefined,
            lstrip_blocks=True,
            trim_blocks=True
        )
        env.filters['to_yaml'] = lambda x: yaml.dump(x, default_flow_style=False)
        env.filters['to_json'] = lambda x: json.dumps(x)

        container_registry = f"registry.{self.domain}"
        template_vars = {
            'project_name': self.app_name,
            'k8s_namespace': self.namespace,
            'domain_name': self.domain,
            'container_registry': container_registry,
            'admin_username': self.secrets['admin_username'],
            'thinkube_spec': self.thinkube_config,
            'manifest_params': manifest_params,
            'spec_env': spec_env,
            'seaweedfs_endpoint': self.secrets['seaweedfs_endpoint'],
            'deployment_env_from': _env_from(self.app_name, self.declared_secrets),
            'extension': self.is_extension,
            'artifact_repository': _artifact_repository_name(self.app_name, self.is_extension),
            'artifact_secret': _artifact_secret_name(self.app_name, self.is_extension),
            'extension_filesystems': _EXTENSION_FILESYSTEMS,
            'platform_addresses': _PLATFORM_ADDRESSES,
            'gpu_nodes': self._place_gpu_containers(),
            'gpu_limits': _gpu_placement.read_limits(self.thinkube_config),
            **_home_folder_vars(os.environ),
        }

        k8s_dir = app_path / 'k8s'
        k8s_dir.mkdir(parents=True, exist_ok=True)

        generated_files = {}

        # Determine deployment type
        deployment_config = self.thinkube_config.get('spec', {}).get('deployment', {})
        deployment_type = deployment_config.get('type', 'app')
        is_knative = deployment_type == 'knative'
        containers = self.thinkube_config.get('spec', {}).get('containers', [])
        services = self.thinkube_config.get('spec', {}).get('services', [])
        has_workflows = 'workflows' in services
        has_gpu = any(c.get('gpu', {}).get('count') for c in containers)
        quota_req_mem, quota_lim_mem, quota_req_cpu, quota_lim_cpu = _gpu_namespace_quota(has_gpu, containers)
        needs_storage = (
            'storage' in services or
            has_gpu or
            any('volume' in c for c in containers)
        )

        # 1. namespace.yaml
        generated_files['namespace.yaml'] = f"""apiVersion: v1
kind: Namespace
metadata:
  name: {self.namespace}
  labels:
    app.kubernetes.io/name: {self.app_name}
    app.kubernetes.io/managed-by: argocd
"""

        # 1b. resource-policies.yaml (LimitRange + ResourceQuota)
        generated_files['resource-policies.yaml'] = f"""apiVersion: v1
kind: LimitRange
metadata:
  name: default-resources
  namespace: {self.namespace}
spec:
  limits:
    - type: Container
      default:
        memory: "256Mi"
        cpu: "250m"
      defaultRequest:
        memory: "64Mi"
        cpu: "25m"
---
apiVersion: v1
kind: ResourceQuota
metadata:
  name: resource-budget
  namespace: {self.namespace}
spec:
  hard:
    requests.memory: "{quota_req_mem}"
    limits.memory: "{quota_lim_mem}"
    requests.cpu: "{quota_req_cpu}"
    limits.cpu: "{quota_lim_cpu}"
"""

        # 2. Files an earlier generator wrote with credentials in them
        for retired in _RETIRED_MANIFESTS:
            (k8s_dir / retired).unlink(missing_ok=True)

        # 3. app-metadata.yaml
        containers_json = json.dumps(containers)
        generated_files['app-metadata.yaml'] = f"""apiVersion: v1
kind: ConfigMap
metadata:
  name: {self.app_name}-metadata
  namespace: {self.namespace}
data:
  app_name: "{self.app_name}"
  containers: |
    {containers_json}
  {_PARAMETERS_KEY}: {json.dumps(_encode_parameters(manifest_params))}
  {_spec_env.ENV_KEY}: {json.dumps(_spec_env.encode(self.spec_env_given))}
"""

        if is_knative:
            generated_files['knative-service.yaml'] = env.get_template('knative-service.j2').render(**template_vars)
        else:
            generated_files['deployments.yaml'] = env.get_template('deployment-separate.j2').render(**template_vars)
            generated_files['services.yaml'] = env.get_template('services-separate.j2').render(**template_vars)
            generated_files['ingress.yaml'] = env.get_template('httproute.j2').render(**template_vars)
            generated_files['paused-backend.yaml'] = env.get_template('paused-backend.yaml.j2').render(**template_vars)

        # The discovery ConfigMap, with the deploy's values it recorded
        generated_files[_service_config.MANIFEST] = _service_config.manifest(
            _service_config.request_for(
                app_name=self.app_name,
                domain=self.domain,
                namespace=self.namespace,
                config=self.thinkube_config,
                **self._recorded_deploy(),
            ),
            extension=self.is_extension,
        )

        if needs_storage:
            generated_files['storage-pvc.yaml'] = env.get_template('storage-pvc.j2').render(**template_vars)

        if has_workflows:
            generated_files['workflows.yaml'] = env.get_template('workflows.j2').render(**template_vars)

        has_access = _has_extension_access(self.thinkube_config)
        if has_access:
            generated_files[_EXTENSION_ACCESS_MANIFEST] = env.get_template('extension-access.j2').render(**template_vars)

        # build-workflow.yaml
        system_username = os.environ.get('SYSTEM_USERNAME')
        master_node_name = os.environ.get('MASTER_NODE_NAME')
        if not system_username:
            raise ValueError("SYSTEM_USERNAME env var not set")
        if not master_node_name:
            raise ValueError("MASTER_NODE_NAME env var not set")
        # The cluster's architectures, or those of them thinkube.yaml declares
        # (scripts/build_architectures.py); a Knative app cannot declare them.
        declared = _declared_architectures(self.thinkube_config.get('spec', {}))
        if declared is not None and is_knative:
            raise ValueError(
                "spec.architectures needs deployment type app: Knative on this platform "
                "does not allow node selection"
            )
        nodes = self.core_v1.list_node().items
        architectures = _app_architectures(
            _cluster_architectures(n.metadata.labels for n in nodes), declared
        )
        control_plane_architecture = _node_label_architecture(
            ((n.metadata.name, n.metadata.labels) for n in nodes), master_node_name
        )
        workflow_vars = {
            **template_vars,
            'system_username': system_username,
            'master_node_name': master_node_name,
            **_architecture_render_vars(architectures, control_plane_architecture),
        }
        generated_files['build-workflow.yaml'] = env.get_template('build-workflow.j2').render(**workflow_vars)

        # kustomization.yaml
        generated_files['kustomization.yaml'] = _kustomization_content(
            app_name=self.app_name,
            container_registry=container_registry,
            containers=containers,
            resources=_kustomization_resources(
                is_knative=is_knative,
                needs_storage=needs_storage,
                has_workflows=has_workflows,
                extension=self.is_extension,
                has_access=has_access,
            ),
            has_workflows=has_workflows,
        )

        # argocd-postsync-hook.yaml — read existing one rather than regenerate
        # (it contains deployment reporting logic that doesn't change)
        existing_postsync = k8s_dir / 'argocd-postsync-hook.yaml'
        if existing_postsync.exists():
            generated_files['argocd-postsync-hook.yaml'] = existing_postsync.read_text()

        # Write all files to k8s/
        # An extension's namespace is Control's, with Control's own limits and quota
        if self.is_extension:
            for filename in _NAMESPACE_RESOURCES:
                generated_files.pop(filename, None)
                (k8s_dir / filename).unlink(missing_ok=True)
        for filename, content in generated_files.items():
            (k8s_dir / filename).write_text(content)

        self._apply_build_template(generated_files['build-workflow.yaml'])

        logger.info(f"Regenerated {len(generated_files)} manifest files for {self.app_name}")
        return generated_files

    def _apply_build_template(self, content: str):
        """Make the cluster's build WorkflowTemplate the one just written to k8s/.

        ArgoCD does not sync it, and the build a push starts runs from the
        template already in the cluster. The commit that regenerated k8s/
        is pushed after this, so its build already builds every container
        thinkube.yaml declares.
        """
        from app.services.deploy_identity import deploy_api_client

        [body] = [d for d in yaml.safe_load_all(content) if d and d.get('kind') == 'WorkflowTemplate']
        name = body['metadata']['name']
        namespace = body['metadata']['namespace']
        writer = client.CustomObjectsApi(deploy_api_client())
        args = dict(group='argoproj.io', version='v1alpha1', namespace=namespace, plural='workflowtemplates')
        try:
            existing = writer.get_namespaced_custom_object(name=name, **args)
        except ApiException as e:
            if e.status != 404:
                raise RuntimeError(f"Cannot read WorkflowTemplate {namespace}/{name}: {e.reason}") from e
            try:
                writer.create_namespaced_custom_object(body=body, **args)
            except ApiException as create_error:
                raise RuntimeError(
                    f"Cannot create WorkflowTemplate {namespace}/{name}: {create_error.reason}"
                ) from create_error
            return
        body['metadata']['resourceVersion'] = existing['metadata']['resourceVersion']
        try:
            writer.replace_namespaced_custom_object(name=name, body=body, **args)
        except ApiException as e:
            raise RuntimeError(f"Cannot update WorkflowTemplate {namespace}/{name}: {e.reason}") from e

    @staticmethod
    def _declared_secrets(app_path: Path):
        """The secrets manifest.yaml declares. Every application has a manifest."""
        manifest_path = app_path / 'manifest.yaml'
        if not manifest_path.exists():
            raise FileNotFoundError(f"manifest.yaml not found at {manifest_path}")
        with open(manifest_path, 'r') as f:
            return _declared_secrets_of(yaml.safe_load(f))

    def _apply_app_secret(self):
        """Make <app>-secrets hold the declared secrets the store holds, and record the usage.

        An application that declares none has no such Secret: one left from an
        earlier declaration is removed.
        """
        from app.db.session import get_session_local
        from app.models.secrets import Secret
        from app.services.app_secret_usage import record_usage
        from app.services.secrets_service import secrets_service

        name = _secret_resource_name(self.app_name)
        db = get_session_local()()
        try:
            names = [s.name for s in self.declared_secrets]
            stored = {
                row.name: row
                for row in (db.query(Secret).filter(Secret.name.in_(names)).all() if names else [])
            }
            data = _secret_data(
                self.declared_secrets,
                lambda n: secrets_service.decrypt(stored[n].encrypted_value) if n in stored else None,
            )

            from app.services.deploy_identity import deploy_api_client

            writer = client.CoreV1Api(deploy_api_client())
            if not self.declared_secrets:
                try:
                    writer.delete_namespaced_secret(name, self.namespace)
                except ApiException as e:
                    if e.status != 404:
                        raise RuntimeError(f"Cannot remove Secret {self.namespace}/{name}: {e.reason}") from e
            else:
                body = _secret_manifest(self.app_name, self.namespace, data)
                try:
                    writer.replace_namespaced_secret(name, self.namespace, body)
                except ApiException as e:
                    if e.status != 404:
                        raise RuntimeError(f"Cannot update Secret {self.namespace}/{name}: {e.reason}") from e
                    writer.create_namespaced_secret(self.namespace, body)

            record_usage(db, self.app_name, sorted(data))
        finally:
            db.close()

    @staticmethod
    def _present_secret_names(declared) -> set:
        """Which declared names the Secrets store holds. Only those names are asked."""
        if not declared:
            return set()
        from app.db.session import get_session_local
        from app.models.secrets import Secret

        db = get_session_local()()
        try:
            rows = db.query(Secret.name).filter(Secret.name.in_([s.name for s in declared])).all()
            return {row[0] for row in rows}
        finally:
            db.close()

    def _container_env(self) -> Dict[str, str]:
        """The plain environment variables the app's running containers carry, by name.

        An app deployed before the parameter values were recorded still holds
        them here, which is what lets a regeneration keep them.
        """
        config.load_incluster_config()
        out: Dict[str, str] = {}
        try:
            # Only this app's: an extension shares Control's namespace
            deployments = client.AppsV1Api().list_namespaced_deployment(
                self.namespace, label_selector=f"app.kubernetes.io/name={self.app_name}"
            ).items
        except ApiException:
            return out
        for deployment in deployments:
            for container in deployment.spec.template.spec.containers or []:
                for variable in container.env or []:
                    if variable.value is not None:
                        out.setdefault(variable.name, variable.value)
        return out

    def _recorded_deploy(self) -> Dict[str, str]:
        """The template, template version, description and deploy date of the
        app's last template deploy, from its discovery ConfigMap in the cluster."""
        name = _service_config.configmap_name(self.app_name, self.is_extension)
        where = f"ConfigMap {self.namespace}/{name}"
        try:
            configmap = self.core_v1.read_namespaced_config_map(name, self.namespace)
        except ApiException as e:
            raise ValueError(
                f"Cannot read {where}, which records the template {self.app_name} was deployed from: "
                f"{e.status} {e.reason}. Redeploy the app from its template (redeploy_template) to write it"
            ) from e
        return _service_config.recorded_deploy(configmap.data, where)

    def _read_manifest_params(self, app_path: Path) -> Dict[str, str]:
        """The parameters manifest.yaml declares, with the values the app was deployed with.

        The values are in the app-metadata ConfigMap; an app deployed before
        they were recorded has them in its running containers instead, and
        regenerating writes them back. Regenerating without them would drop
        them from the manifests, so a parameter found in neither place stops
        the regeneration.
        """
        with open(app_path / 'manifest.yaml', 'r') as f:
            names = _declared_parameter_names(yaml.safe_load(f))
        if not names:
            return {}
        name = f'{self.app_name}-metadata'
        try:
            cm = self.core_v1.read_namespaced_config_map(name, self.namespace)
        except ApiException as e:
            raise RuntimeError(
                f"Cannot read ConfigMap {self.namespace}/{name}, which holds the "
                f"parameters {self.app_name} was deployed with: {e.reason}"
            ) from e
        return _recorded_parameter_values(names, cm.data or {}, self.app_name, self._container_env())

    def _read_spec_env(self) -> Dict[str, str]:
        """The spec.env variables' values: as given at the last deploy, else their defaults.

        The values given at deploy are in the app-metadata ConfigMap. A
        variable without a default that the ConfigMap does not record stops
        the regeneration, naming it.
        """
        if not _spec_env.declared(self.thinkube_config):
            self.spec_env_given = {}
            return {}
        name = f'{self.app_name}-metadata'
        try:
            cm = self.core_v1.read_namespaced_config_map(name, self.namespace)
        except ApiException as e:
            raise RuntimeError(
                f"Cannot read ConfigMap {self.namespace}/{name}, which holds the "
                f"spec.env values {self.app_name} was deployed with: {e.reason}"
            ) from e
        self.spec_env_given = _spec_env.recorded(cm.data or {})
        return _spec_env.resolve(self.thinkube_config, self.spec_env_given, self.app_name)
