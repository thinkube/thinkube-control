# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: Apache-2.0

"""API endpoints for Jupyter virtualenv management

Uses Kubernetes Jobs via Ansible playbook for venv builds on GPU nodes.
Venvs are stored on local hostPath (/var/lib/jupyterhub-venvs) for fast I/O.
After build, venvs are synced to other GPU nodes via rsync.
"""

import os
import re
import json
import logging
import asyncio
from typing import List, Dict, Any, Optional
from datetime import datetime, timezone
from uuid import UUID, uuid4
from pathlib import Path
import tempfile
import yaml

from fastapi import APIRouter, Depends, HTTPException, Query, Body
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session
from pydantic import BaseModel

from app.core.api_tokens import get_current_user_dual_auth
from app.db.session import get_db, SessionLocal
from app.models.jupyter_venvs import JupyterVenv
from app.services import detached
from app.services.scrub import Scrubber
from app.services.ansible_environment import ansible_env
from app.core.config import settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/jupyter-venvs", tags=["jupyter-venvs"])


# The package lists of the built-in environments live in one file in the
# thinkube repository, read by the install (build-venvs.sh) and by a rebuild
# from here, so the two builds cannot drift apart.
VENV_PACKAGES_FILE = Path(
    "/home/thinkube/thinkube-platform/core/thinkube/ansible/40_thinkube/core/jupyterhub/venv-packages.txt"
)
# Which of those sections need a GPU (venv_gpu_sections), in the same repository,
# read by the notebook servers' venv setup too.
VENV_VARS_FILE = VENV_PACKAGES_FILE.parent / "vars" / "venvs.yaml"

# Installs that need their own pip flags, added after a template's packages.
TEMPLATE_DETAILS = {
    "fine-tuning": {
        "description": "Fine-tuning venv with bitsandbytes, peft, trl and Meep²",
        "sections": ["fine-tuning", "meepsquared"],
        "special_installs": [],
    },
    "fine-tuning-unsloth": {
        "description": "The fine-tuning venv with Unsloth",
        "sections": ["fine-tuning", "unsloth"],
        "special_installs": [
            "unsloth_zoo==2026.10.7 --no-deps",
            "unsloth==2026.10.7 --no-deps",
        ],
    },
    "agent-dev": {
        "description": "Agent development venv: the OpenAI Agents SDK, OpenTelemetry, faiss and tiktoken",
        "special_installs": [],
    },
}


def read_package_sections(path: Path = VENV_PACKAGES_FILE) -> Dict[str, List[str]]:
    """Read venv-packages.txt: [section] headers, one package per line, # comments."""
    if not path.is_file():
        raise FileNotFoundError(
            f"{path} not found; it holds the package lists of the built-in venvs "
            "and comes with the thinkube repository"
        )
    sections: Dict[str, List[str]] = {}
    current = None
    for raw in path.read_text().splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        header = re.fullmatch(r"\[([a-z-]+)\]", line)
        if header:
            current = header.group(1)
            sections[current] = []
        elif current is None:
            raise ValueError(f"{path}: package '{line}' is outside any [section]")
        else:
            sections[current].append(line)
    return sections


def gpu_sections(path: Path = VENV_VARS_FILE) -> List[str]:
    """The sections of venv-packages.txt whose packages need a GPU."""
    if not path.is_file():
        raise FileNotFoundError(f"{path} not found; it lists the venv sections that need a GPU and comes with the thinkube repository")
    listed = (yaml.safe_load(path.read_text()) or {}).get("venv_gpu_sections")
    if not isinstance(listed, list):
        raise ValueError(f"{path}: venv_gpu_sections, the list of venv sections that need a GPU, is missing")
    return listed


def venv_templates() -> Dict[str, Dict[str, Any]]:
    """The built-in venv templates, their packages read from venv-packages.txt."""
    sections = read_package_sections()
    needs_gpu = set(gpu_sections())
    used = {"base"} | {s for name, details in TEMPLATE_DETAILS.items() for s in details.get("sections", [name])}
    for name in sorted(used):
        if not sections.get(name):
            raise ValueError(f"{VENV_PACKAGES_FILE}: section [{name}] is missing or empty")
    return {
        name: {
            "name": name,
            "description": details["description"],
            "packages": sections["base"] + [p for s in details.get("sections", [name]) for p in sections[s]],
            "special_installs": details["special_installs"],
            "needs_gpu": any(s in needs_gpu for s in details.get("sections", [name])),
        }
        for name, details in TEMPLATE_DETAILS.items()
    }


# Pydantic models
class CreateVenvRequest(BaseModel):
    """Request to create a new venv"""
    name: str
    packages: Optional[List[str]] = None  # Additional packages beyond template
    parent_template: Optional[str] = None  # "fine-tuning" or "agent-dev"
    # Whether the venv needs a GPU: it is then built on and copied to the GPU nodes
    # only. A venv made from a template takes the template's; one without a template
    # must say.
    needs_gpu: Optional[bool] = None


class VenvResponse(BaseModel):
    """Response for venv details"""
    id: str
    name: str
    packages: List[str]
    # The nodes whose copy holds another requirement than the package list's, after an update of some nodes only
    node_packages: Dict[str, List[str]] = {}
    status: str
    output: Optional[str]
    is_template: bool
    parent_template_id: Optional[str]
    needs_gpu: bool
    venv_path: Optional[str]
    architecture: Optional[str]
    architectures_built: List[str] = []
    created_at: str
    started_at: Optional[str]
    completed_at: Optional[str]
    created_by: str
    duration: Optional[float]


class BuildVenvRequest(BaseModel):
    """Request to build a venv"""
    force: bool = False  # Force rebuild even if exists


class ArchitectureBuildRequest(BaseModel):
    """Request to build the custom venvs for one architecture"""
    architecture: str


class BuildResponse(BaseModel):
    """Response for build initiation"""
    build_id: str
    status: str
    message: str
    poll_url: str
    warning: Optional[str] = None


# API Endpoints
@router.get("/templates", operation_id="get_venv_templates")
def get_venv_templates(
    current_user: dict = Depends(get_current_user_dual_auth)
):
    """Get available venv templates"""
    templates = []
    for key, template in venv_templates().items():
        templates.append({
            "id": key,
            "name": template["name"],
            "description": template["description"],
            "package_count": len(template["packages"]),
            "has_special_installs": len(template.get("special_installs", [])) > 0,
            "needs_gpu": template["needs_gpu"],
        })
    return {"templates": templates}


@router.get("/templates/{template_id}", operation_id="get_venv_template_details")
def get_venv_template_details(
    template_id: str,
    current_user: dict = Depends(get_current_user_dual_auth)
):
    """Get details of a specific venv template"""
    if template_id not in venv_templates():
        raise HTTPException(status_code=404, detail="Template not found")

    template = venv_templates()[template_id]
    return {
        "id": template_id,
        "name": template["name"],
        "description": template["description"],
        "packages": template["packages"],
        "special_installs": template.get("special_installs", []),
        "needs_gpu": template["needs_gpu"],
    }


@router.post("", response_model=VenvResponse, operation_id="create_jupyter_venv")
async def create_jupyter_venv(
    request: CreateVenvRequest,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user_dual_auth)
):
    """Create a new Jupyter virtualenv"""
    try:
        # Check if venv name already exists
        if request.name in venv_templates():
            raise HTTPException(
                status_code=400,
                detail=f"'{request.name}' is a built-in template; build the template itself to rebuild it, or choose another name",
            )
        existing = db.query(JupyterVenv).filter_by(name=request.name).first()
        if existing:
            raise HTTPException(status_code=400, detail=f"Venv '{request.name}' already exists")

        # Validate name (alphanumeric, hyphens, underscores only)
        import re
        if not re.match(r'^[a-zA-Z][a-zA-Z0-9_-]*$', request.name):
            raise HTTPException(
                status_code=400,
                detail="Venv name must start with a letter and contain only letters, numbers, hyphens, and underscores"
            )

        # Build package list
        packages = []
        parent_template_id = None
        needs_gpu = request.needs_gpu

        if request.parent_template:
            if request.parent_template not in venv_templates():
                raise HTTPException(status_code=400, detail=f"Unknown template: {request.parent_template}")

            # Get template packages
            template = venv_templates()[request.parent_template]
            packages = template["packages"] + template["special_installs"]
            if needs_gpu is not None and needs_gpu != template["needs_gpu"]:
                raise HTTPException(
                    status_code=400,
                    detail=f"The template {request.parent_template} "
                           f"{'needs' if template['needs_gpu'] else 'does not need'} a GPU; a venv made from it does the same",
                )
            needs_gpu = template["needs_gpu"]

            # Find or create template record
            template_record = db.query(JupyterVenv).filter_by(
                name=request.parent_template,
                is_template=True
            ).first()
            if template_record:
                parent_template_id = template_record.id

        # Add additional packages
        if request.packages:
            packages.extend(request.packages)

        if not packages:
            raise HTTPException(status_code=400, detail="No packages specified. Use a template or provide packages.")
        if needs_gpu is None:
            raise HTTPException(
                status_code=400,
                detail="needs_gpu is required for a venv without a template: true builds and keeps it on the GPU nodes only, "
                       "false on every node",
            )

        # Create database record
        venv = JupyterVenv(
            id=uuid4(),
            name=request.name,
            packages=packages,
            status="pending",
            is_template=False,
            parent_template_id=parent_template_id,
            needs_gpu=needs_gpu,
            created_by=current_user.get("preferred_username", "unknown")
        )
        db.add(venv)
        db.commit()

        return VenvResponse(**venv.to_dict())

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to create venv: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to create venv: {str(e)}")


@router.get("", operation_id="list_jupyter_venvs")
def list_jupyter_venvs(
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    include_templates: bool = Query(False, description="Include template venvs"),
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user_dual_auth)
):
    """List all Jupyter virtualenvs"""
    query = db.query(JupyterVenv)

    if not include_templates:
        query = query.filter(JupyterVenv.is_template == False)

    # Get total count
    total = query.count()

    # Apply pagination
    venvs = query.order_by(
        JupyterVenv.created_at.desc()
    ).offset(skip).limit(limit).all()

    return {
        "venvs": [VenvResponse(**venv.to_dict()) for venv in venvs],
        "total": total
    }


@router.get("/{venv_id}", response_model=VenvResponse, operation_id="get_jupyter_venv")
def get_jupyter_venv(
    venv_id: UUID,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user_dual_auth)
):
    """Get details of a specific venv"""
    venv = db.query(JupyterVenv).filter_by(id=venv_id).first()

    if not venv:
        raise HTTPException(status_code=404, detail="Venv not found")

    return VenvResponse(**venv.to_dict())


@router.post("/{venv_id}/build", response_model=BuildResponse, operation_id="build_jupyter_venv")
async def build_jupyter_venv(
    venv_id: UUID,
    request: Optional[BuildVenvRequest] = None,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user_dual_auth)
):
    """Start building a Jupyter venv and return at once with the id to poll.

    The build runs as a Kubernetes Job on a GPU node with a hostPath volume,
    then the venv is synced to the other GPU nodes. It takes minutes; this
    call does not wait for it. Poll get_jupyter_venv until status is
    success or failed; get_venv_build_logs has the build's log.

    The built-in venvs (fine-tuning, agent-dev) are not built here: they
    come from the venvs release that notebook servers download, built by
    99_build_venvs.yaml. A template is the starting point of a custom venv.
    """
    venv = db.query(JupyterVenv).filter_by(id=venv_id).first()

    if not venv:
        raise HTTPException(status_code=404, detail="Venv not found")

    if venv.is_template:
        raise HTTPException(
            status_code=400,
            detail=(
                f"'{venv.name}' is a built-in venv from the venvs release and is not built here. "
                "Rebuild the release with ansible/40_thinkube/core/jupyterhub/99_build_venvs.yaml, "
                "or create a custom venv from this template."
            ),
        )

    # Check if already building
    if venv.status == "building":
        raise HTTPException(status_code=400, detail="Venv is already being built")

    # No body means no force: a caller that only names the venv gets the plain build.
    force = bool(request and request.force)

    # Check if already built and not forcing
    if venv.status == "success" and not force:
        raise HTTPException(status_code=400, detail="Venv already built. Use force=true to rebuild.")

    # Reset status for new build
    venv.status = "building"
    venv.output = None
    venv.started_at = datetime.now(timezone.utc)
    venv.completed_at = None
    db.commit()

    # Detached from this request: an in-process caller (the MCP bridge) would
    # otherwise wait for the whole build before it got the answer.
    detached.start(f"venv-build:{venv.id}", _execute_venv_build(str(venv.id)))

    return BuildResponse(
        build_id=str(venv.id),
        status="building",
        message="Build started on a GPU node; poll get_jupyter_venv for its status",
        poll_url=f"/jupyter-venvs/{venv.id}",
        warning="The build takes minutes and shows no output while packages install. Poll the status until it is success or failed."
    )


@router.post("/build-for-architecture", operation_id="build_venvs_for_architecture")
async def build_venvs_for_architecture(
    request: ArchitectureBuildRequest,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user_dual_auth)
):
    """Build every custom venv that is not yet built for one architecture; answers at once.

    A custom venv is built for the architectures the cluster has when it is
    built. A node of a new architecture that joins later has none of them
    until this runs; tk_images rebuild calls it for each architecture once
    the images exist and the new nodes are schedulable. A venv that is
    already built for the architecture is left alone, and built-in venvs,
    which come from the venvs release, are never built here. Each venv
    building says building until it succeeds or fails; poll get_jupyter_venv.
    """
    from app.services.node_manager import node_manager

    architecture = request.architecture
    cluster = node_manager.get_cluster_architectures()
    if architecture not in cluster:
        raise HTTPException(
            status_code=400,
            detail=f"No node of architecture {architecture!r} in the cluster; it has {', '.join(cluster)}",
        )

    venvs = db.query(JupyterVenv).filter(
        JupyterVenv.status == "success",
        JupyterVenv.is_template == False,  # noqa: E712  SQL comparison
    ).all()
    building = [v for v in venvs if architecture not in (v.architectures_built or [])]
    for venv in building:
        venv.status = "building"
        venv.output = None
        venv.started_at = datetime.now(timezone.utc)
        venv.completed_at = None
    db.commit()

    # The task name is the one a full build uses, so the reconciliation that
    # marks orphaned builds failed covers these too.
    for venv in building:
        detached.start(f"venv-build:{venv.id}", _execute_venv_architecture_build(str(venv.id), architecture))

    return {
        "architecture": architecture,
        "building": [v.name for v in building],
        "already_built": sorted(v.name for v in venvs if v not in building),
    }


@router.get("/{venv_id}/logs", operation_id="get_venv_build_logs")
async def get_venv_build_logs(
    venv_id: UUID,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user_dual_auth)
):
    """Get build log files for a venv"""
    venv = db.query(JupyterVenv).filter_by(id=venv_id).first()

    if not venv:
        raise HTTPException(status_code=404, detail="Venv not found")

    # Find log files
    log_dir = Path(f"/tmp/thinkube-venvs/{venv.name}")
    logs = []

    if log_dir.exists():
        for log_file in sorted(log_dir.glob("build-*.log"), reverse=True):
            stats = log_file.stat()
            logs.append({
                "filename": log_file.name,
                "path": str(log_file),
                "size": stats.st_size,
                "created": stats.st_ctime,
                "modified": stats.st_mtime
            })

    return {"logs": logs[:10]}  # Return last 10 build logs


@router.get("/{venv_id}/logs/{filename}", operation_id="download_venv_build_log")
async def download_venv_build_log(
    venv_id: UUID,
    filename: str,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user_dual_auth)
):
    """Download a specific build log file"""
    venv = db.query(JupyterVenv).filter_by(id=venv_id).first()

    if not venv:
        raise HTTPException(status_code=404, detail="Venv not found")

    # Validate filename (prevent directory traversal)
    if ".." in filename or "/" in filename:
        raise HTTPException(status_code=400, detail="Invalid filename")

    log_file = Path(f"/tmp/thinkube-venvs/{venv.name}/{filename}")
    if not log_file.exists():
        raise HTTPException(status_code=404, detail="Log file not found")

    return FileResponse(log_file, media_type="text/plain", filename=filename)


@router.delete("/{venv_id}", operation_id="delete_jupyter_venv")
async def delete_jupyter_venv(
    venv_id: UUID,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user_dual_auth)
):
    """Remove a custom venv from every node and forget it; answers at once.

    The venv lives on each node's own disk, so the removal runs as one short
    Job per node. The record says deleting until it is gone; a removal that
    fails leaves the record as delete_failed with the reason, and can be
    asked for again. Templates cannot be deleted; a venv that is building
    must finish first.
    """
    venv = db.query(JupyterVenv).filter_by(id=venv_id).first()

    if not venv:
        raise HTTPException(status_code=404, detail="Venv not found")

    if venv.is_template:
        raise HTTPException(status_code=400, detail="Cannot delete template venvs")

    if venv.status == "building":
        raise HTTPException(status_code=400, detail="Cannot delete venv while building")

    if venv.status == "deleting":
        raise HTTPException(status_code=400, detail="Venv is already being removed")

    venv.status = "deleting"
    venv.output = None
    db.commit()

    detached.start(f"venv-delete:{venv.id}", _execute_venv_delete(str(venv.id)))

    return {
        "message": f"Venv '{venv.name}' is being removed from every node; poll get_jupyter_venv until it is gone",
        "status": "deleting",
        "poll_url": f"/jupyter-venvs/{venv.id}",
    }


@router.put("/{venv_id}/packages", operation_id="update_venv_packages")
async def update_venv_packages(
    venv_id: UUID,
    body: Dict[str, Any] = Body(...),
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user_dual_auth)
):
    """Update the package list for a venv (before building)"""
    venv = db.query(JupyterVenv).filter_by(id=venv_id).first()

    if not venv:
        raise HTTPException(status_code=404, detail="Venv not found")

    if venv.is_template:
        raise HTTPException(status_code=400, detail="Cannot modify template venvs")

    if venv.status == "building":
        raise HTTPException(status_code=400, detail="Cannot modify venv while building")

    packages = body.get("packages", [])
    if not packages:
        raise HTTPException(status_code=400, detail="Packages list cannot be empty")

    venv.packages = packages
    venv.status = "pending"  # Reset status since packages changed
    db.commit()

    return {"message": "Packages updated successfully", "packages": venv.packages}


class UpdatePackageRequest(BaseModel):
    """One package to install into a built venv, as a pip requirement"""
    package: str
    # The nodes whose copy of the venv is updated, by node name; each must hold a copy. Omitted: every node that
    # holds one.
    nodes: Optional[List[str]] = None


def requirement_name(spec: str) -> str:
    """The distribution name a pip requirement names: 'tk-llm[openai] @ git+...' -> 'tk-llm'."""
    return re.split(r"[\[@=<>!~; ]", spec.strip(), maxsplit=1)[0].lower().replace("_", "-")


def requirement_key(spec: str) -> tuple:
    """What a requirement replaces in a package list: its name and its environment marker.

    'vllm @ <arm64 wheel> ; platform_machine == "aarch64"' and the same package
    for x86_64 are two requirements, one per platform; an update of one keeps
    the other. The marker is compared without its spaces.
    """
    marker = spec.split(";", 1)[1] if ";" in spec else ""
    return requirement_name(spec), "".join(marker.split())


def pinned_constraints(packages: List[str], package: str) -> List[str]:
    """The venv's version pins an update must keep: its 'name==version' requirements, the updated one left out.

    pip takes them as constraints, so installing one package cannot lower or
    raise a pinned one through a dependency; when it would have to, pip
    refuses with the conflict. Requirements by URL or with pip options are
    not version pins and are left out. A constraint names no extras (pip
    refuses them there), so 'name[extra]==version' is kept as
    'name==version', with its environment marker.
    """
    pins = []
    for spec in packages:
        requirement = spec.split(";", 1)[0]
        if "==" not in requirement or "@" in requirement or spec.strip().startswith("-") or " --" in spec:
            continue
        if requirement_key(spec) == requirement_key(package):
            continue
        pins.append(re.sub(r"\[[^\]]*\]", "", spec.strip(), count=1))
    return pins


def node_requirements(packages: List[str], node_packages: Dict[str, List[str]], node: str) -> List[str]:
    """What a node's copy of the venv holds: the package list, with the node's own requirements in place of the
    list's requirements of the same name and environment marker."""
    own = node_packages.get(node, [])
    replaced = {requirement_key(p) for p in own}
    return [p for p in packages if requirement_key(p) not in replaced] + list(own)


def update_constraints(packages: List[str], node_packages: Dict[str, List[str]], package: str,
                       nodes: Optional[List[str]]) -> List[str]:
    """The version pins an update of `package` keeps on the nodes it changes (every node when `nodes` is None).

    The playbook passes one set of pins to every node it changes, so those
    nodes must pin alike. A node that pins otherwise is updated on its own.
    """
    expected = pinned_constraints(packages, package)
    changed = nodes if nodes is not None else sorted(node_packages)
    by_node = {node: pinned_constraints(node_requirements(packages, node_packages, node), package)
               for node in changed}
    if nodes is not None and by_node:
        expected = by_node[nodes[0]]
    differ = sorted(node for node, pins in by_node.items() if pins != expected)
    if differ:
        raise HTTPException(
            status_code=409,
            detail=(f"the copies on {', '.join(differ)} pin other versions than "
                    f"{'the package list' if nodes is None else nodes[0]} ({node_packages}); "
                    "update each of them on its own, with nodes"),
        )
    return expected


def recorded_update(packages: List[str], node_packages: Dict[str, List[str]], package: str,
                    nodes: Optional[List[str]]) -> tuple:
    """(package list, node_packages) after `package` was installed on `nodes` (every node when None).

    An update of every node puts the requirement in the package list and takes
    it out of every node's own. An update of some nodes leaves the package list
    as it is and records the requirement as those nodes' own, unless the list
    already says it.
    """
    key = requirement_key(package)
    if nodes is None:
        kept = [p for p in packages if requirement_key(p) != key] + [package]
        own = {node: [r for r in reqs if requirement_key(r) != key] for node, reqs in node_packages.items()}
        return kept, {node: reqs for node, reqs in own.items() if reqs}
    own = {node: list(reqs) for node, reqs in node_packages.items()}
    listed = package in packages
    for node in nodes:
        reqs = [r for r in own.get(node, []) if requirement_key(r) != key] + ([] if listed else [package])
        if reqs:
            own[node] = reqs
        else:
            own.pop(node, None)
    return list(packages), own


@router.post("/{venv_id}/packages/update", response_model=BuildResponse, operation_id="update_venv_package")
async def update_venv_package(
    venv_id: UUID,
    request: UpdatePackageRequest,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user_dual_auth)
):
    """Install one package into a built custom venv, in place, on every node that holds it or on the nodes named.

    pip install --upgrade of that one requirement, nothing else rebuilt: a
    minute, where a build takes many. For a package that changes while the
    rest of the venv does not, such as one installed from a repository at a
    commit: give the requirement with the new commit. The venv's package list
    keeps the new requirement in place of the old one of the same name and
    the same environment marker; a requirement for another platform stays.
    The venv's version pins ('name==version') hold during the install: an
    update that would change one fails with pip's conflict, before anything
    is installed.

    nodes names the nodes whose copy is updated (each node keeps its own copy
    on its own disk); each must hold one. The update is refused while a
    training runs on one of them, and only then: without nodes, while a
    training runs on any node. After an update of some nodes the package list
    is unchanged, and node_packages says which node holds which requirement in
    place of the list's; an update of every node, or a build, makes them one
    again. Poll get_jupyter_venv until status is success or failed.
    """
    venv = db.query(JupyterVenv).filter_by(id=venv_id).first()
    if not venv:
        raise HTTPException(status_code=404, detail="Venv not found")
    if venv.is_template:
        raise HTTPException(status_code=400, detail="A built-in venv comes from the venvs release and is not changed here")
    if venv.status != "success":
        raise HTTPException(status_code=400, detail=f"The venv is {venv.status}; a package is installed into a built venv")
    package = request.package.strip()
    if not package:
        raise HTTPException(status_code=400, detail="package must be a pip requirement")
    nodes = request.nodes
    if nodes is not None:
        nodes = [n.strip() for n in nodes]
        if not nodes or any(not n for n in nodes) or len(set(nodes)) != len(nodes):
            raise HTTPException(status_code=400, detail="nodes names each node to update once; omit it for every node")
    node_packages = dict(venv.node_packages or {})
    update_constraints(venv.packages, node_packages, package, nodes)
    # A node's copy is not changed while a training runs on that node, under the training's process. A training is
    # a resumable job of Forge's at the Scheduler.
    from app.services import scheduler_jobs
    try:
        trainings = await scheduler_jobs.running_trainings()
    except scheduler_jobs.SchedulerError as e:
        raise HTTPException(status_code=502, detail=f"whether a training runs could not be read: {e}")
    blocking = [t for t in trainings if nodes is None or t["node"] in nodes]
    if blocking:
        training = blocking[0]
        scope = "every node" if nodes is None else ", ".join(nodes)
        raise HTTPException(
            status_code=409,
            detail=(f"a training runs on {training['node']} ({training['name']}, since {training.get('started_at')}): "
                    f"the update changes the venv on {scope}, and a node's copy is not changed while a training runs "
                    "there. Update it once the training has ended, or name with nodes the nodes where none runs."),
        )

    venv.status = "building"
    venv.output = None
    venv.started_at = datetime.now(timezone.utc)
    venv.completed_at = None
    db.commit()

    detached.start(f"venv-update:{venv.id}", _execute_venv_package_update(str(venv.id), package, nodes))
    return BuildResponse(
        build_id=str(venv.id),
        status="building",
        message=(f"Installing {requirement_name(package)} into {venv.name} on "
                 f"{'every node' if nodes is None else ', '.join(nodes)}; poll get_jupyter_venv for its status"),
        poll_url=f"/jupyter-venvs/{venv.id}",
    )


def venv_task_running(venv_id: str, status: str) -> bool:
    """Whether this process holds the task behind a venv record that says building or deleting."""
    if status == "deleting":
        return detached.running(f"venv-delete:{venv_id}")
    return detached.running(f"venv-build:{venv_id}") or detached.running(f"venv-update:{venv_id}")


async def _execute_venv_package_update(venv_id: str, package: str, nodes: Optional[List[str]] = None) -> None:
    """Install one package into the venv through update_venv_package.yaml and record it: in the package list after
    an update of every node, in node_packages after an update of some nodes (see update_venv_package).

    A failed update leaves the venv as it was, built and usable: the record
    goes back to success and its output says what failed. A node the update
    changed before another node failed keeps the new requirement and is not
    recorded; the output names the log that says which nodes were changed.
    """
    db = SessionLocal()()
    try:
        venv = db.query(JupyterVenv).filter_by(id=venv_id).first()
        if not venv:
            logger.error(f"Venv {venv_id} not found")
            return
        node_packages = dict(venv.node_packages or {})
        extra_vars = {"venv_name": venv.name, "package": package,
                      "constraints": update_constraints(venv.packages, node_packages, package, nodes)}
        if nodes is not None:
            extra_vars["only_nodes"] = nodes
        try:
            return_code, _, log_file = await _run_venv_playbook(venv, "update_venv_package.yaml", extra_vars)
        except Exception as e:
            return_code, reason = 1, str(e)
        else:
            reason = (f"Update failed with return code {return_code}; a copy whose update failed is as it was, and "
                      f"the log says which nodes were changed. Log: {log_file}")
        name = requirement_name(package)
        where = "every node" if nodes is None else ", ".join(nodes)
        if return_code == 0:
            venv.packages, venv.node_packages = recorded_update(venv.packages, node_packages, package, nodes)
            venv.output = f"Updated {name} on {where}. Log: {log_file}"
            logger.info(f"Venv {venv.name}: {name} updated on {where}")
        else:
            venv.output = reason
            logger.error(f"Venv {venv.name}: update of {name} failed: {reason}")
        venv.status = "success"
        venv.completed_at = datetime.now(timezone.utc)
        db.commit()
    finally:
        db.close()


# Background task for venv build
async def _execute_venv_build(venv_id: str) -> None:
    """Execute venv build using Ansible playbook.

    This runs as a background task and:
    1. Runs Ansible playbook that creates K8s Job on GPU node
    2. The Job builds venv to local hostPath
    3. After success, syncs to other GPU nodes via rsync
    4. Updates database with status
    """
    db = SessionLocal()()

    try:
        venv = db.query(JupyterVenv).filter_by(id=venv_id).first()
        if not venv:
            logger.error(f"Venv {venv_id} not found")
            return

        logger.info(f"Starting venv build for {venv.name}")

        try:
            result = await _run_ansible_build(venv)

            if result["success"]:
                venv.status = "success"
                venv.output = result.get("output", "Build completed successfully")
                venv.venv_path = (
                    f"/var/lib/jupyterhub-venvs/<arch>/{venv.name}"
                    if venv.is_template
                    else f"/var/lib/jupyterhub-venvs/custom/{venv.name}"
                )
                archs = result.get("architectures", [])
                venv.architectures_built = archs
                # Every copy is built from the package list
                venv.node_packages = {}
                venv.architecture = archs[0] if archs else result.get("architecture", "unknown")
                logger.info(f"Venv build succeeded for {venv.name} (architectures: {archs})")
            else:
                venv.status = "failed"
                venv.output = result.get("error", "Build failed")
                logger.error(f"Venv build failed for {venv.name}: {result.get('error')}")

        except Exception as e:
            logger.error(f"Venv build error for {venv.name}: {e}")
            venv.status = "failed"
            venv.output = f"Build error: {str(e)}"

        finally:
            venv.completed_at = datetime.now(timezone.utc)
            db.commit()

    finally:
        db.close()


async def read_process_output(stream, log_file, scrub: Optional[Scrubber] = None) -> List[str]:
    """Copy a process's output to the log as it comes and return its lines.

    Read in chunks, not lines: a playbook step can answer with one line of
    any length (a sync that lists every file of a venv is megabytes), and a
    line reader with a limit raises on it and loses the build. Credentials
    are blanked line by line before anything is written.
    """
    lines: List[str] = []
    pending = ""

    def emit(line: str, end: str) -> None:
        line = scrub.clean(line) if scrub is not None else line
        lines.append(line.rstrip())
        log_file.write(line + end)

    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        pending += chunk.decode("utf-8", errors="replace")
        *complete, pending = pending.split("\n")
        for line in complete:
            emit(line, "\n")
        log_file.flush()
    if pending:
        emit(pending, "")
        log_file.flush()
    return lines


_ARCH_MARKER = re.compile(r"Architecture marker written: (amd64|arm64|[a-z0-9_]+)\b")


def built_architectures(output_lines: List[str]) -> List[str]:
    """The architectures a build wrote its marker for, from the playbook's output.

    Ansible's verbose output can carry a Job's whole log inside one line, so
    the marker is matched wherever it appears, not at a line's end.
    """
    found: List[str] = []
    for line in output_lines:
        for arch in _ARCH_MARKER.findall(line):
            if arch not in found:
                found.append(arch)
    return sorted(found)


async def _run_venv_playbook(venv, playbook: str, extra_vars: Dict[str, Any]) -> tuple[int, List[str], Path]:
    """Run one of the venv playbooks for ``venv`` and return (return code, output lines, log file)."""
    playbook_path = Path(f"/home/thinkube/thinkube-control/ansible/playbooks/{playbook}")
    if not playbook_path.exists():
        raise FileNotFoundError(f"Playbook not found: {playbook_path}")

    extra_vars = ansible_env.prepare_auth_vars(dict(extra_vars))
    extra_vars["kubeconfig"] = os.environ.get("KUBECONFIG", "/home/thinkube/.kube/config")
    domain_name = settings.DOMAIN_NAME
    extra_vars["harbor_registry"] = f"registry.{domain_name}"

    temp_vars_fd, temp_vars_path = tempfile.mkstemp(suffix=".yml", prefix="venv-vars-")
    try:
        with os.fdopen(temp_vars_fd, "w") as f:
            yaml.dump(extra_vars, f)
    except:
        os.close(temp_vars_fd)
        raise

    cmd = [
        "ansible-playbook",
        "-i", str(ansible_env.get_inventory_path()),
        str(playbook_path),
        "-e", f"@{temp_vars_path}",
    ]
    env = ansible_env.get_environment(context="template")
    scrub = Scrubber.for_run(extra_vars, env)

    log_dir = Path("/tmp/thinkube-venvs") / venv.name
    log_dir.mkdir(parents=True, exist_ok=True)
    stem = playbook.split("_")[0]
    log_file = log_dir / f"{stem}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.log"

    try:
        logger.info(f"Running: {' '.join(cmd)}")
        with open(log_file, "w") as f:
            f.write(f"=== VENV {stem.upper()} LOG ===\n")
            f.write(f"Venv: {venv.name}\n")
            f.write(f"Started: {datetime.now()}\n")
            f.write(f"\n=== ANSIBLE OUTPUT ===\n")
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                limit=1024 * 1024,
                env=env,
            )
            output_lines = await read_process_output(process.stdout, f, scrub)
            return_code = await process.wait()
            f.write(f"\n=== COMPLETED ===\n")
            f.write(f"Return code: {return_code}\n")
            f.write(f"Finished: {datetime.now()}\n")
        return return_code, output_lines, log_file
    finally:
        try:
            os.unlink(temp_vars_path)
        except:
            pass


async def _run_ansible_build(venv) -> Dict[str, Any]:
    """Build a venv on every architecture through build_venv.yaml.

    Returns:
        Dict with success, output/error, and architectures
    """
    # A template is the built-in venv: its build replaces the release's copy
    # in place on every node instead of adding a custom one.
    extra_vars = {
        "venv_name": venv.name,
        "packages": json.dumps(venv.packages),  # JSON string for Ansible
        "is_template": bool(venv.is_template),
        "needs_gpu": venv.needs_gpu,
    }
    try:
        return_code, output_lines, log_file = await _run_venv_playbook(venv, "build_venv.yaml", extra_vars)
    except Exception as e:
        return {"success": False, "error": str(e)}

    if return_code == 0:
        architectures = built_architectures(output_lines)
        return {
            "success": True,
            "output": f"Build completed. Log: {log_file}",
            "architectures": architectures,
            "architecture": architectures[0] if architectures else "unknown",
        }
    return {
        "success": False,
        "error": f"Build failed with return code {return_code}. Log: {log_file}",
    }


async def _execute_venv_architecture_build(venv_id: str, architecture: str) -> None:
    """Build one custom venv for one more architecture and record it.

    The venv's builds for its other architectures stay in place and usable;
    only the record's status follows this build.
    """
    db = SessionLocal()()
    try:
        venv = db.query(JupyterVenv).filter_by(id=venv_id).first()
        if not venv:
            logger.error(f"Venv {venv_id} not found")
            return

        extra_vars = {
            "venv_name": venv.name,
            "packages": json.dumps(venv.packages),
            "is_template": False,
            "needs_gpu": venv.needs_gpu,
            "target_architecture": architecture,
        }
        try:
            return_code, output_lines, log_file = await _run_venv_playbook(venv, "build_venv.yaml", extra_vars)
            if return_code == 0 and architecture in built_architectures(output_lines):
                venv.architectures_built = sorted(set(venv.architectures_built or []) | {architecture})
                venv.status = "success"
                venv.output = f"Built for {architecture}. Log: {log_file}"
                logger.info(f"Venv {venv.name} built for {architecture}")
            else:
                venv.status = "failed"
                venv.output = (
                    f"Build for {architecture} failed with return code {return_code}; "
                    f"its builds for {', '.join(venv.architectures_built or [])} are unchanged. Log: {log_file}"
                )
                logger.error(f"Venv {venv.name} build for {architecture} failed: {log_file}")
        except Exception as e:
            logger.error(f"Venv {venv.name} build for {architecture} error: {e}")
            venv.status = "failed"
            venv.output = f"Build for {architecture} error: {e}"
        finally:
            venv.completed_at = datetime.now(timezone.utc)
            db.commit()
    finally:
        db.close()


async def _execute_venv_delete(venv_id: str) -> None:
    """Remove a venv from every node through delete_venv.yaml, then forget the record."""
    db = SessionLocal()()
    try:
        venv = db.query(JupyterVenv).filter_by(id=venv_id).first()
        if not venv:
            logger.error(f"Venv {venv_id} not found")
            return
        try:
            return_code, _, log_file = await _run_venv_playbook(venv, "delete_venv.yaml", {"venv_name": venv.name})
        except Exception as e:
            return_code, log_file = 1, None
            reason = str(e)
        else:
            reason = f"Removal failed with return code {return_code}. Log: {log_file}"

        if return_code == 0:
            log_dir = Path(f"/tmp/thinkube-venvs/{venv.name}")
            if log_dir.exists():
                import shutil
                shutil.rmtree(log_dir, ignore_errors=True)
            db.delete(venv)
            db.commit()
            logger.info(f"Venv {venv.name} removed from every node and forgotten")
        else:
            venv.status = "delete_failed"
            venv.output = reason
            venv.completed_at = datetime.now(timezone.utc)
            db.commit()
            logger.error(f"Venv {venv.name} removal failed: {reason}")
    finally:
        db.close()
