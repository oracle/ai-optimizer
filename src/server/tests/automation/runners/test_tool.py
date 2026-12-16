"""Agent access to an approved sandbox."""

import asyncio
import os
from uuid import uuid4

import pytest

from server.app.automation.runners.base import ExecutionIdentity, RunnerResult, execution_identity
from server.app.automation.runners.fake import FakeRunner
from server.app.automation.runners.tool import sandbox_tool
from server.app.automation.schemas import ExecutionProfileDefinition
from server.app.core.settings import settings


@pytest.mark.unit
async def test_sandbox_tool_uses_job_scope_and_cleans_up(monkeypatch):
    runner = FakeRunner(RunnerResult(0, b"result", b"diagnostic"))
    monkeypatch.setattr("server.app.automation.runners.tool.configured_runner", lambda _profile: runner)
    profile = ExecutionProfileDefinition(
        kind="execution_profile", image="example/image@sha256:" + "a" * 64, runner="local"
    )
    tool = sandbox_tool(profile)
    identity = ExecutionIdentity(uuid4(), uuid4(), uuid4())
    token = execution_identity.set(identity)
    try:
        result = await tool.ainvoke({"command": ["python3", "--version"]})
    finally:
        execution_identity.reset(token)
    assert result == {"exit_code": 0, "stdout": "result", "stderr": "diagnostic"}
    assert not runner.requests


@pytest.mark.integration
async def test_concurrent_agent_sandboxes_use_distinct_resources(monkeypatch):
    image = os.getenv("AIO_TEST_PODMAN_IMAGE")
    if not image:
        pytest.skip("Set AIO_TEST_PODMAN_IMAGE to a locally cached image")
    monkeypatch.setattr(settings, "automation_local_runner_enabled", True)
    profile = ExecutionProfileDefinition(kind="execution_profile", image=image, runner="local")
    tool = sandbox_tool(profile)
    token = execution_identity.set(ExecutionIdentity(uuid4(), uuid4(), uuid4()))
    try:
        results = await asyncio.gather(
            *[tool.ainvoke({"command": ["/bin/sh", "-c", f"printf {number}"]}) for number in (1, 2)]
        )
    finally:
        execution_identity.reset(token)
    assert [result["stdout"] for result in results] == ["1", "2"]
