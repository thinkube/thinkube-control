# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: Apache-2.0

"""
The files of a new Knative service template.

A Knative service template is a manifest.yaml, a thinkube.yaml with
spec.deployment.type knative, a Containerfile and a server that answers
/health; with tests on, also a unittest file and run_tests.sh, which the
build runs. The templates differ only in the fields of KnativeServiceSpec,
so the files are written from them. The server is Python's standard
library only: the image is python-base and installs nothing.
"""

import re
from dataclasses import dataclass, field
from typing import Dict, List

import yaml

# A repository name of GitHub, and an application name of Kubernetes once
# deployed: lowercase letters, digits and hyphens.
NAME = re.compile(r"^[a-z][a-z0-9-]{1,48}[a-z0-9]$")
ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")
# The container sizes of thinkube.yaml (scripts/namespace_quota.py CONTAINER_SIZES).
SIZES = ("small", "medium", "large", "xlarge")
# Variables the platform sets in every container of a Knative app
# (templates/k8s/knative-service.j2), and PORT, which Knative sets.
RESERVED_ENV = (
    "APP_NAME", "APP_TITLE", "DOMAIN_NAME", "CONTAINER_REGISTRY", "FRONTEND_URL",
    "APP_URL", "API_BASE_URL", "PUBLIC_ENV_VARS", "PORT",
)
RESERVED_ENV_PREFIXES = ("KEYCLOAK_", "MLFLOW_")
VERSION = "0.1.0"
CONTAINER = "server"
PORT = 8080

HEADER = """# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: MIT
"""


@dataclass
class EnvVar:
    name: str
    description: str
    default: str


@dataclass
class KnativeServiceSpec:
    name: str
    title: str
    description: str
    tags: List[str]
    min_scale: int
    max_scale: int
    container_concurrency: int
    timeout_seconds: int
    size: str
    tests: bool
    env: List[EnvVar] = field(default_factory=list)


def validate(spec: KnativeServiceSpec) -> List[str]:
    """Every field that is wrong, as one message each; empty when the spec is valid."""
    errors = []
    if not NAME.match(spec.name):
        errors.append(
            f"name '{spec.name}': 3 to 50 lowercase letters, digits and hyphens, "
            "starting with a letter and not ending with a hyphen"
        )
    if not spec.title.strip():
        errors.append("title is empty")
    if not spec.description.strip():
        errors.append("description is empty")
    for tag in spec.tags:
        if not tag.strip():
            errors.append("a tag is empty")
    if spec.min_scale < 0:
        errors.append(f"min_scale {spec.min_scale}: 0 or more (0 scales to zero)")
    if spec.max_scale < 1 or spec.max_scale < spec.min_scale:
        errors.append(f"max_scale {spec.max_scale}: at least 1 and at least min_scale")
    if spec.container_concurrency < 0:
        errors.append(f"container_concurrency {spec.container_concurrency}: 0 (no limit) or more")
    if not 1 <= spec.timeout_seconds <= 3600:
        errors.append(f"timeout_seconds {spec.timeout_seconds}: 1 to 3600")
    if spec.size not in SIZES:
        errors.append(f"size '{spec.size}': one of {', '.join(SIZES)}")
    seen = set()
    for var in spec.env:
        if not ENV_NAME.match(var.name):
            errors.append(f"env {var.name!r}: uppercase letters, digits and underscores")
        elif var.name in RESERVED_ENV or var.name.startswith(RESERVED_ENV_PREFIXES):
            errors.append(f"env {var.name}: set by the platform in every app")
        elif var.name in seen:
            errors.append(f"env {var.name}: named twice")
        seen.add(var.name)
        if not var.description.strip():
            errors.append(f"env {var.name}: description is empty")
    return errors


def _yaml(data) -> str:
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=1000)


def manifest_yaml(spec: KnativeServiceSpec) -> str:
    data = {
        "apiVersion": "thinkube.io/v1",
        "kind": "TemplateManifest",
        "metadata": {
            "name": spec.name,
            "title": spec.title,
            "description": spec.description,
            "version": VERSION,
            "author": "Thinkube",
            "tags": ["knative", *[t for t in spec.tags if t != "knative"]],
        },
        "parameters": [],
    }
    return HEADER + "\n" + _yaml(data)


def thinkube_yaml(spec: KnativeServiceSpec) -> str:
    container = {
        "name": CONTAINER,
        "build": ".",
        "port": PORT,
        "size": spec.size,
        "health": "/health",
    }
    if spec.tests:
        container["test"] = {
            "enabled": True,
            "image": "python-base:3.12-slim",
            "command": "./run_tests.sh",
            "one": "./run_tests.sh <file>",
        }
    data = {
        "apiVersion": "thinkube.io/v1",
        "kind": "ThinkubeDeployment",
        "metadata": {"version": VERSION},
        "spec": {
            "deployment": {
                "type": "knative",
                "minScale": spec.min_scale,
                "maxScale": spec.max_scale,
                "containerConcurrency": spec.container_concurrency,
                "timeoutSeconds": spec.timeout_seconds,
            },
            "containers": [container],
        },
    }
    if spec.env:
        data["spec"]["env"] = [
            {"name": v.name, "description": v.description, "default": v.default} for v in spec.env
        ]
    data["spec"]["routes"] = [{"path": "/", "to": CONTAINER}]
    return HEADER + "\n" + _yaml(data)


CONTAINERFILE = HEADER + """
ARG CONTAINER_REGISTRY
FROM ${CONTAINER_REGISTRY}/library/python-base:3.12-slim

WORKDIR /app

COPY server.py /app/server.py

RUN useradd -m -u 1001 service
USER service

ENV PYTHONUNBUFFERED=1

EXPOSE 8080

CMD ["python3", "/app/server.py"]
"""


def server_py(spec: KnativeServiceSpec) -> str:
    settings = "".join(
        f'{v.name} = os.environ[{v.name!r}]  # {v.description}\n' for v in spec.env
    )
    return HEADER + f'''
"""{spec.title}: {spec.description}"""

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_NAME = os.environ["APP_NAME"]
{settings}

def make_handler(app_name):
    """The request handler; /health answers while the server runs."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/health":
                self._send_json(200, {{"status": "healthy", "app": app_name}})
            elif self.path == "/":
                self._send_json(200, {{"app": app_name}})
            else:
                self._send_json(404, {{"error": f"no route {{self.path}}"}})

        def _send_json(self, status, data):
            body = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Handler


if __name__ == "__main__":
    # Knative sets PORT to the container's port (thinkube.yaml port).
    port = int(os.environ["PORT"])
    print(f"{{APP_NAME}} listening on port {{port}}")
    ThreadingHTTPServer(("", port), make_handler(APP_NAME)).serve_forever()
'''


def test_server_py(spec: KnativeServiceSpec) -> str:
    """The tests; the platform's variables are set as a deploy sets them, the template's to their defaults."""
    environment = {"APP_NAME": "test", **{v.name: v.default for v in spec.env}}
    return TEST_SERVER.replace("ENVIRONMENT = {}", f"ENVIRONMENT = {environment!r}")


TEST_SERVER = HEADER + '''
import json
import os
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

# The environment server.py reads at import.
ENVIRONMENT = {}


class Server(unittest.TestCase):
    """The service answers over HTTP."""

    @classmethod
    def setUpClass(cls):
        os.environ.update(ENVIRONMENT)
        import server

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler("test"))
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def get(self, path):
        try:
            with urllib.request.urlopen(self.base + path) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_health_answers(self):
        status, body = self.get("/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "healthy")

    def test_an_unknown_path_is_not_found(self):
        status, _ = self.get("/nothing")
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()
'''

RUN_TESTS = """#!/bin/sh

# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: MIT

# run_tests.sh - Run the tests.
#
#   ./run_tests.sh              every test
#   ./run_tests.sh <file>       one test file

set -e

if [ -n "$1" ]; then
    exec python3 -m unittest "$1"
fi
exec python3 -m unittest discover -p "test_*.py"
"""

GITIGNORE = """# Local Claude Code and Tandem state
.claude/
.tandem/
__pycache__/
"""


def readme(spec: KnativeServiceSpec) -> str:
    env = "".join(f"- `{v.name}`: {v.description} (default `{v.default}`)\n" for v in spec.env)
    tests = (
        "The build runs `./run_tests.sh` (unittest, `test_*.py`) before the image is pushed.\n"
        if spec.tests else "The template has no tests.\n"
    )
    return f"""# {spec.title}

{spec.description}

A Knative service template for Thinkube. Deploy it from Thinkube Control
(Templates), or with the MCP tool `deploy_template`.

- `server.py`: the service; `/health` answers while it runs.
- `thinkube.yaml`: scaling (minScale {spec.min_scale}, maxScale {spec.max_scale},
  containerConcurrency {spec.container_concurrency}, timeoutSeconds {spec.timeout_seconds}),
  size `{spec.size}`, environment.

{tests}
{"## Environment" + chr(10) + chr(10) + env if env else ""}"""


def render(spec: KnativeServiceSpec) -> Dict[str, str]:
    """The template's files, by path; ValueError names every wrong field."""
    errors = validate(spec)
    if errors:
        raise ValueError("; ".join(errors))
    files = {
        "manifest.yaml": manifest_yaml(spec),
        "thinkube.yaml": thinkube_yaml(spec),
        "Containerfile": CONTAINERFILE,
        "server.py": server_py(spec),
        "README.md": readme(spec),
        ".gitignore": GITIGNORE,
    }
    if spec.tests:
        files["test_server.py"] = test_server_py(spec)
        files["run_tests.sh"] = RUN_TESTS
    return files
