# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: Apache-2.0

"""A venv is built and updated at the path a notebook server mounts it at.

pip writes the venv's own path into the first line of every command it
installs in bin/; a venv built at the node's path has commands that do not
run in a notebook server.
"""

import re
from pathlib import Path

import yaml

PLAYBOOKS = Path(__file__).resolve().parents[2] / "ansible/playbooks"


def _notebook_mount_path():
    playbook = yaml.safe_load((PLAYBOOKS / "build_venv.yaml").read_text())
    return playbook[0]["vars"]["venvs_pod_path"]


def test_the_build_mounts_the_venvs_where_a_notebook_server_does():
    assert _notebook_mount_path() == "/home/thinkube/venvs"
    text = (PLAYBOOKS / "build_venv_on_node.yaml").read_text()
    assert 'VENV_PATH="{{ venv_pod_dir }}"' in text
    assert re.search(r'mountPath: "\{\{ venvs_pod_path \}\}"', text)
    assert 'mountPath: "{{ venvs_host_path }}"' not in text


def test_an_update_runs_pip_where_a_notebook_server_mounts_the_venv():
    text = (PLAYBOOKS / "update_venv_package.yaml").read_text()
    playbook = yaml.safe_load(text)
    assert playbook[0]["vars"]["venvs_pod_path"] == _notebook_mount_path()
    assert 'VENV="{{ venvs_pod_path }}/' in text
    assert 'mountPath: "{{ venvs_pod_path }}"' in text
    assert 'mountPath: "{{ venvs_host_path }}"' not in text
