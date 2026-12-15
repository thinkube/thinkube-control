# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: Apache-2.0

"""
GitHub publisher service for Thinkube Control.

Publishes deployed apps as reusable templates to the user's GitHub account.
Handles repo creation, code push, and metadata repo updates.
"""

import json
import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import quote

import aiohttp
import yaml
from app.core.config import settings

logger = logging.getLogger(__name__)

# Files/directories to exclude when publishing an app as a template
PUBLISH_EXCLUDE_PATTERNS = {
    ".git",
    ".deployment-trigger",
    "k8s",  # Generated K8s manifests (platform-specific)
    ".copier-answers.yml",
    "regenerate-manifests.sh",  # Written per deployment with that app's name
    "__pycache__",
    ".pytest_cache",
    "node_modules",
    ".venv",
    "venv",
}


# Copier renders this into the generated application's .copier-answers.yml,
# which records the template release the application came from.
ANSWERS_FILE_TEMPLATE = """# Written by Copier: the template release this application was generated from.
{{ _copier_answers|to_nice_yaml -}}
"""


class GitHubPublisher:
    """Publishes deployed apps as templates to the user's GitHub account."""

    def __init__(self):
        self.github_token = os.environ.get("GITHUB_TOKEN", "")
        self.github_username = os.environ.get("GITHUB_USERNAME", "")
        self.api_base = "https://api.github.com"

        if not self.github_token:
            raise RuntimeError("GITHUB_TOKEN not configured")
        if not self.github_username:
            raise RuntimeError("GITHUB_USERNAME not configured")

    @property
    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"token {self.github_token}",
            "Accept": "application/vnd.github.v3+json",
            "User-Agent": "thinkube-control",
        }

    async def create_or_update_repo(
        self,
        name: str,
        description: str,
        private: bool = True,
    ) -> Dict:
        """Create a GitHub repo in the user's org, or return existing one."""
        async with aiohttp.ClientSession(headers=self._headers) as session:
            # Check if repo exists
            url = f"{self.api_base}/repos/{self.github_username}/{name}"
            async with session.get(url) as resp:
                if resp.status == 200:
                    repo_data = await resp.json()
                    logger.info(f"Repo {self.github_username}/{name} already exists, will update")

                    # Update description if changed
                    if repo_data.get("description") != description:
                        async with session.patch(url, json={
                            "description": description,
                            "private": private,
                        }) as patch_resp:
                            if patch_resp.status == 200:
                                repo_data = await patch_resp.json()

                    return repo_data

            # Create new repo in the token owner's account
            create_url = f"{self.api_base}/user/repos"
            payload = {
                "name": name,
                "description": description,
                "private": private,
                "auto_init": False,
                "has_issues": True,
                "has_projects": False,
                "has_wiki": False,
            }

            async with session.post(create_url, json=payload) as resp:
                if resp.status == 201:
                    repo_data = await resp.json()
                    logger.info(f"Created repo {self.github_username}/{name}")
                    return repo_data
                body = await resp.text()
                raise RuntimeError(f"Failed to create repo: {resp.status} {body}")

    def push_template_code(
        self,
        repo_name: str,
        source_path: Path,
        release_tag: str,
        exclude_patterns: Optional[set] = None,
    ) -> None:
        """Copy app source to a temp directory, init git, push to GitHub, and tag the release.

        The template gets the Copier answers file template, so applications
        generated from it record the release they came from. A release tag that
        already exists on GitHub is refused: the app's metadata.version must be
        bumped to publish again.
        """
        if exclude_patterns is None:
            exclude_patterns = PUBLISH_EXCLUDE_PATTERNS

        import tempfile
        staging_dir = Path(tempfile.mkdtemp(prefix="thinkube-publish-"))

        try:
            # Copy files, excluding patterns
            for item in source_path.iterdir():
                if item.name in exclude_patterns:
                    continue
                dest = staging_dir / item.name
                if item.is_dir():
                    shutil.copytree(item, dest, ignore=shutil.ignore_patterns(*exclude_patterns))
                else:
                    shutil.copy2(item, dest)
            (staging_dir / ".copier-answers.yml.jinja").write_text(ANSWERS_FILE_TEMPLATE)

            # Init git and push
            remote_url = f"https://x-access-token:{self.github_token}@github.com/{self.github_username}/{repo_name}.git"

            cmds = [
                ["git", "init"],
                ["git", "checkout", "-b", "main"],
                ["git", "config", "user.name", "thinkube-control"],
                ["git", "config", "user.email", f"thinkube-control@{settings.DOMAIN_NAME}"],
                ["git", "add", "-A"],
                ["git", "commit", "-m", "Publish as template from Thinkube"],
                ["git", "remote", "add", "origin", remote_url],
                ["git", "push", "-u", "origin", "main", "--force"],
                ["git", "tag", release_tag],
                ["git", "push", "origin", release_tag],
            ]

            for cmd in cmds:
                result = subprocess.run(
                    cmd,
                    cwd=staging_dir,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                if result.returncode != 0 and cmd[1] != "remote":
                    # git remote add fails if already exists, that's ok
                    hint = (
                        f"\nRelease {release_tag} is already published; bump metadata.version in thinkube.yaml."
                        if cmd[1:3] == ["push", "origin"] and cmd[3] == release_tag else ""
                    )
                    raise RuntimeError(
                        f"Git command failed: {' '.join(cmd)}\n"
                        f"stderr: {result.stderr}{hint}"
                    )

            logger.info(f"Pushed template code to {self.github_username}/{repo_name} and tagged {release_tag}")

        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)

    async def update_metadata_repo(
        self,
        template_entry: Dict,
    ) -> None:
        """Add or update a template entry in the user's metadata repo."""
        metadata_repo = f"{self.github_username}-metadata"
        file_path = "repositories.json"

        async with aiohttp.ClientSession(headers=self._headers) as session:
            # Ensure metadata repo exists
            await self._ensure_metadata_repo(session, metadata_repo)

            # Fetch current repositories.json
            url = f"{self.api_base}/repos/{self.github_username}/{metadata_repo}/contents/{file_path}"
            current_data = None
            sha = None

            async with session.get(url) as resp:
                if resp.status == 200:
                    file_info = await resp.json()
                    sha = file_info["sha"]
                    import base64
                    content = base64.b64decode(file_info["content"]).decode()
                    current_data = json.loads(content)

            if current_data is None:
                current_data = {
                    "version": "1.0.0",
                    "description": f"Template metadata for {self.github_username}",
                    "repositories": [],
                }

            # Update or add the template entry
            repos = current_data.get("repositories", [])
            found = False
            for i, repo in enumerate(repos):
                if repo.get("name") == template_entry["name"]:
                    repos[i] = template_entry
                    found = True
                    break
            if not found:
                repos.append(template_entry)

            current_data["repositories"] = repos

            # Write back
            import base64
            new_content = base64.b64encode(
                json.dumps(current_data, indent=2).encode()
            ).decode()

            payload = {
                "message": f"Update template: {template_entry['name']}",
                "content": new_content,
            }
            if sha:
                payload["sha"] = sha

            async with session.put(url, json=payload) as resp:
                if resp.status not in (200, 201):
                    body = await resp.text()
                    raise RuntimeError(
                        f"Failed to update metadata repo: {resp.status} {body}"
                    )

            logger.info(f"Updated metadata repo with template: {template_entry['name']}")

    async def _ensure_metadata_repo(
        self,
        session: aiohttp.ClientSession,
        repo_name: str,
    ) -> None:
        """Create the metadata repo if it doesn't exist."""
        url = f"{self.api_base}/repos/{self.github_username}/{repo_name}"
        async with session.get(url) as resp:
            if resp.status == 200:
                return

        # Create it in the token owner's account
        create_url = f"{self.api_base}/user/repos"
        payload = {
            "name": repo_name,
            "description": f"Template metadata for {self.github_username}",
            "private": True,
            "auto_init": True,
        }

        async with session.post(create_url, json=payload) as resp:
            if resp.status != 201:
                body = await resp.text()
                raise RuntimeError(f"Failed to create metadata repo: {resp.status} {body}")
            logger.info(f"Created metadata repo {self.github_username}/{repo_name}")
            # Wait a moment for GitHub to initialize the repo
            import asyncio
            await asyncio.sleep(2)

    async def repo_exists(self, name: str) -> bool:
        """Whether the user's account holds a repository of this name."""
        async with aiohttp.ClientSession(headers=self._headers) as session:
            async with session.get(f"{self.api_base}/repos/{self.github_username}/{name}") as resp:
                if resp.status == 200:
                    return True
                if resp.status == 404:
                    return False
                raise RuntimeError(f"Cannot read {self.github_username}/{name} on GitHub: {resp.status} {await resp.text()}")

    async def listed_template(self, name: str) -> Optional[str]:
        """The full name (account/repository) of the template of this name in
        the user's metadata repo, or None when it lists none."""
        url = f"{self.api_base}/repos/{self.github_username}/{self.github_username}-metadata/contents/repositories.json"
        async with aiohttp.ClientSession(headers=self._headers) as session:
            async with session.get(url) as resp:
                if resp.status == 404:
                    return None
                if resp.status != 200:
                    raise RuntimeError(f"Cannot read the template list {url}: {resp.status} {await resp.text()}")
                import base64
                listed = json.loads(base64.b64decode((await resp.json())["content"]).decode())
        for repo in listed.get("repositories", []):
            if repo.get("name") == name:
                return repo.get("full_name") or name
        return None

    async def create_knative_service_template(self, spec, private: bool = True) -> Dict:
        """Write a new Knative service template, push it to a new repository and list it in the catalogue.

        spec is a knative_scaffold.KnativeServiceSpec. A repository that
        exists, or a name the template list already has, is refused: this action
        only creates.
        """
        import tempfile

        from app.services import knative_scaffold

        files = knative_scaffold.render(spec)
        if await self.repo_exists(spec.name):
            raise FileExistsError(
                f"github.com/{self.github_username}/{spec.name} exists; choose another name"
            )
        listed = await self.listed_template(spec.name)
        if listed is not None:
            raise FileExistsError(
                f"the template list already has {spec.name} ({listed}); choose another name"
            )

        repo_data = await self.create_or_update_repo(name=spec.name, description=spec.description, private=private)
        repo_url = repo_data["html_url"]

        staging = Path(tempfile.mkdtemp(prefix="thinkube-knative-"))
        try:
            for path, content in files.items():
                (staging / path).write_text(content)
            if "run_tests.sh" in files:
                (staging / "run_tests.sh").chmod(0o755)
            self.push_template_code(
                repo_name=spec.name,
                source_path=staging,
                release_tag=f"v{knative_scaffold.VERSION}",
            )
        finally:
            shutil.rmtree(staging)

        template_entry = {
            "name": spec.name,
            "org": self.github_username,
            "full_name": f"{self.github_username}/{spec.name}",
            "description": spec.description,
            "type": "application_template",
            "github_url": repo_url,
            "ssh_url": f"git@github.com:{self.github_username}/{spec.name}.git",
            "clone_for_development": False,
            "deployment_type": "knative",
            "tags": ["knative", *[t for t in spec.tags if t != "knative"]],
        }
        await self.update_metadata_repo(template_entry)

        from app.services.metadata_fetcher import _memory_cache
        _memory_cache.pop("repositories", None)

        return {
            "template_name": spec.name,
            "repo_url": repo_url,
            "release": f"v{knative_scaffold.VERSION}",
            "files": sorted(files),
        }

    async def publish_app_as_template(
        self,
        app_name: str,
        template_name: str,
        description: str,
        tags: List[str],
        private: bool = True,
    ) -> Dict:
        """
        Full publish flow: create repo, push code, update metadata.

        Returns summary dict with repo URL and metadata status.
        """
        apps_dir = Path("/home/thinkube/apps")
        app_path = apps_dir / app_name

        if not app_path.exists():
            raise FileNotFoundError(f"App '{app_name}' not found at {app_path}")

        # A deploy reads thinkube.yaml, and its metadata.version becomes the
        # template's release tag.
        thinkube_path = app_path / "thinkube.yaml"
        if not thinkube_path.exists():
            raise ValueError(f"App '{app_name}' has no thinkube.yaml — cannot publish as template")
        with open(thinkube_path) as f:
            thinkube_config = yaml.safe_load(f)
        version = (thinkube_config.get("metadata") or {}).get("version")
        if not version:
            raise ValueError(
                f"thinkube.yaml of '{app_name}' has no metadata.version. Add one, for example "
                'version: "0.1.0"; it becomes the template\'s release tag.'
            )
        # "app" is the schema's default for spec.deployment.type.
        deployment_type = (thinkube_config.get("spec", {}).get("deployment") or {}).get("type", "app")

        # Step 1: Create or update GitHub repo
        repo_data = await self.create_or_update_repo(
            name=template_name,
            description=description,
            private=private,
        )
        repo_url = repo_data.get("html_url", f"https://github.com/{self.github_username}/{template_name}")

        # Step 2: Push code
        self.push_template_code(
            repo_name=template_name,
            source_path=app_path,
            release_tag=f"v{version}",
        )

        # Step 3: Update metadata repo
        template_entry = {
            "name": template_name,
            "org": self.github_username,
            "full_name": f"{self.github_username}/{template_name}",
            "description": description,
            "type": "application_template",
            "github_url": repo_url,
            "ssh_url": f"git@github.com:{self.github_username}/{template_name}.git",
            "clone_for_development": False,
            "deployment_type": deployment_type,
        }

        if tags:
            template_entry["tags"] = tags

        await self.update_metadata_repo(template_entry)

        # Step 4: Invalidate metadata cache
        from app.services.metadata_fetcher import _memory_cache
        _memory_cache.pop("repositories", None)

        return {
            "template_name": template_name,
            "repo_url": repo_url,
            "org": self.github_username,
            "metadata_updated": True,
        }
