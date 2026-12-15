# Copyright Alejandro Martínez Corriá and the Thinkube contributors
# SPDX-License-Identifier: Apache-2.0

"""Creating a Knative service template only creates: a name that is a
repository of the account, or a template the account's list already has,
is refused before anything is written."""

import asyncio

import pytest

from app.services import github_publisher, knative_scaffold

SPEC = knative_scaffold.KnativeServiceSpec(
    name="tkt-texplitter", title="Splitter", description="Splits text", tags=["text"],
    min_scale=0, max_scale=1, container_concurrency=1, timeout_seconds=60, size="small", tests=False,
)


@pytest.fixture
def publisher(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_USERNAME", "someone")
    p = github_publisher.GitHubPublisher()
    p.written = []

    async def create_or_update_repo(**kwargs):
        p.written.append(kwargs)
        return {"html_url": "https://github.com/someone/x"}

    monkeypatch.setattr(p, "create_or_update_repo", create_or_update_repo)
    return p


def test_a_template_the_list_has_from_another_account_is_refused_and_nothing_is_written(publisher, monkeypatch):
    async def repo_exists(name):
        return False

    async def listed_template(name):
        return "kubexlat/tkt-texplitter"

    monkeypatch.setattr(publisher, "repo_exists", repo_exists)
    monkeypatch.setattr(publisher, "listed_template", listed_template)

    with pytest.raises(FileExistsError, match="kubexlat/tkt-texplitter"):
        asyncio.run(publisher.create_knative_service_template(SPEC))
    assert publisher.written == []


def test_a_repository_of_the_account_is_refused_and_nothing_is_written(publisher, monkeypatch):
    async def repo_exists(name):
        return True

    monkeypatch.setattr(publisher, "repo_exists", repo_exists)

    with pytest.raises(FileExistsError, match="someone/tkt-texplitter"):
        asyncio.run(publisher.create_knative_service_template(SPEC))
    assert publisher.written == []
