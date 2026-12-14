# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: Apache-2.0

"""A new Knative service template is written from its fields, and its own tests pass."""

import subprocess
import sys

import pytest
import yaml

from app.services import knative_scaffold as ks


def spec(**changes):
    values = dict(
        name="tkt-greeter",
        title="Greeter",
        description="Says hello.",
        tags=["demo"],
        min_scale=0,
        max_scale=3,
        container_concurrency=5,
        timeout_seconds=30,
        size="small",
        tests=True,
        env=[ks.EnvVar(name="GREETING", description="What it says", default="Hello")],
    )
    values.update(changes)
    return ks.KnativeServiceSpec(**values)


def test_the_files_carry_the_fields():
    files = ks.render(spec())
    assert sorted(files) == [
        ".gitignore", "Containerfile", "README.md", "manifest.yaml",
        "run_tests.sh", "server.py", "test_server.py", "thinkube.yaml",
    ]
    manifest = yaml.safe_load(files["manifest.yaml"])
    assert manifest["kind"] == "TemplateManifest"
    assert manifest["metadata"]["name"] == "tkt-greeter"
    assert manifest["metadata"]["tags"] == ["knative", "demo"]
    config = yaml.safe_load(files["thinkube.yaml"])
    assert config["metadata"]["version"] == "0.1.0"
    assert config["spec"]["deployment"] == {
        "type": "knative", "minScale": 0, "maxScale": 3, "containerConcurrency": 5, "timeoutSeconds": 30,
    }
    container = config["spec"]["containers"][0]
    assert container["size"] == "small" and container["health"] == "/health"
    assert container["test"]["command"] == "./run_tests.sh"
    assert config["spec"]["env"] == [{"name": "GREETING", "description": "What it says", "default": "Hello"}]
    assert config["spec"]["routes"] == [{"path": "/", "to": "server"}]


def test_without_tests_there_is_no_test():
    files = ks.render(spec(tests=False, env=[]))
    assert "test_server.py" not in files and "run_tests.sh" not in files
    config = yaml.safe_load(files["thinkube.yaml"])
    assert "test" not in config["spec"]["containers"][0]
    assert "env" not in config["spec"]


@pytest.mark.parametrize(
    "changes, message",
    [
        (dict(name="Bad_Name"), "name"),
        (dict(title=" "), "title"),
        (dict(min_scale=-1), "min_scale"),
        (dict(max_scale=0), "max_scale"),
        (dict(min_scale=4, max_scale=3), "max_scale"),
        (dict(timeout_seconds=0), "timeout_seconds"),
        (dict(size="huge"), "size"),
        (dict(env=[ks.EnvVar("APP_NAME", "x", "y")]), "set by the platform"),
        (dict(env=[ks.EnvVar("MLFLOW_X", "x", "y")]), "set by the platform"),
        (dict(env=[ks.EnvVar("lower", "x", "y")]), "uppercase"),
        (dict(env=[ks.EnvVar("A", "x", "1"), ks.EnvVar("A", "x", "2")]), "named twice"),
    ],
)
def test_a_wrong_field_is_named(changes, message):
    with pytest.raises(ValueError, match=message):
        ks.render(spec(**changes))


def test_the_written_template_passes_its_own_tests(tmp_path):
    for path, content in ks.render(spec()).items():
        (tmp_path / path).write_text(content)
    result = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-p", "test_*.py"],
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "Ran 2 tests" in result.stderr
