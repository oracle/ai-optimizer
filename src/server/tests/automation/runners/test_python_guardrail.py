"""Python guardrail protocol runs through a sandbox runner."""

import os
from uuid import uuid4

import pytest

from server.app.automation.execution import _run_guardrails
from server.app.automation.runners.base import (
    ExecutionIdentity,
    RunnerError,
    RunnerRequest,
    RunnerResult,
    execution_identity,
)
from server.app.automation.runners.fake import FakeRunner
from server.app.automation.runners.local import PodmanRunner
from server.app.automation.runners.python_guardrail import run_python_guardrail
from server.app.automation.schemas import ExecutionLimits, ExecutionProfileDefinition


@pytest.mark.unit
async def test_guardrail_decision_and_cleanup():
    profile = ExecutionProfileDefinition(
        kind="execution_profile", image="example/image@sha256:" + "a" * 64, runner="local"
    )
    request = RunnerRequest(uuid4(), uuid4(), uuid4(), profile, ("ignored",))
    runner = FakeRunner(RunnerResult(0, b'{"passed":true,"message":"accepted"}'))
    assert await run_python_guardrail(runner, request, "def check(value): return {}", {"x": 1}) == {
        "passed": True,
        "message": "accepted",
    }
    assert not runner.requests
    runner.result = RunnerResult(0, b'{"passed":"yes"}')
    with pytest.raises(RunnerError, match="invalid decision"):
        await run_python_guardrail(runner, request, "def check(value): return {}", {})
    assert not runner.requests


@pytest.mark.unit
async def test_workflow_guardrail_uses_job_identity_and_fails_closed(monkeypatch):
    profile = ExecutionProfileDefinition(
        kind="execution_profile", image="example/image@sha256:" + "a" * 64, runner="local"
    )
    runner = FakeRunner(RunnerResult(0, b'{"passed":true,"message":"accepted"}'))
    monkeypatch.setattr("server.app.automation.runners.config.configured_runner", lambda _profile: runner)
    binding = {
        "placement": "output",
        "spec": {"mode": "python", "configuration": {"code": "def check(value): pass"}},
        "resolved_profile": {"spec": profile.model_dump(mode="json")},
    }
    denied = await _run_guardrails([binding], "output", {})
    assert denied[0]["status"] == "ERROR" and not denied[0]["passed"]
    token = execution_identity.set(ExecutionIdentity(uuid4(), uuid4(), uuid4()))
    try:
        accepted = await _run_guardrails([binding], "output", {})
        assert accepted[0]["status"] == "PASSED" and accepted[0]["passed"]
    finally:
        execution_identity.reset(token)


@pytest.mark.integration
async def test_python_guardrail_in_real_podman():
    image = os.getenv("AIO_TEST_PYTHON_IMAGE")
    if not image:
        pytest.skip("Set AIO_TEST_PYTHON_IMAGE to a cached digest-pinned Python image")
    profile = ExecutionProfileDefinition(kind="execution_profile", image=image, runner="local")
    request = RunnerRequest(uuid4(), uuid4(), uuid4(), profile, ("ignored",))
    result = await run_python_guardrail(
        PodmanRunner(ExecutionLimits()),
        request,
        'def check(value): return {"passed": value["count"] > 0, "message": "checked"}',
        {"count": 1},
    )
    assert result == {"passed": True, "message": "checked"}
