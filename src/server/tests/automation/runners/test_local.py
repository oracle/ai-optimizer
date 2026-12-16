"""Podman sandbox policy and local runtime behavior."""

import json
import os
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from server.app.automation.runners.base import RunnerError, RunnerRequest
from server.app.automation.runners.local import PodmanRunner
from server.app.automation.schemas import ExecutionLimits, ExecutionProfileDefinition


def request(image: str, command: tuple[str, ...] = ("/bin/sh", "-c", "printf ready")) -> RunnerRequest:
    return RunnerRequest(
        job_id=uuid4(),
        step_id=uuid4(),
        attempt_id=uuid4(),
        profile=ExecutionProfileDefinition(kind="execution_profile", image=image, runner="local"),
        command=command,
    )


@pytest.mark.unit
async def test_local_sandbox_fails_closed_and_uses_restricted_flags(monkeypatch):
    runner = PodmanRunner(ExecutionLimits())
    control = AsyncMock(return_value=(0, b"created"))
    monkeypatch.setattr(runner, "_control", control)
    spec = request("example/image@sha256:" + "a" * 64)
    handle = await runner.create(spec)
    assert control.await_args is not None
    args = control.await_args.args
    assert "--network=none" in args and "--read-only" in args and "--cap-drop=all" in args
    assert "--security-opt=no-new-privileges" in args and "--user=65532:65532" in args
    assert "--pids-limit" in args and "--memory" in args and "--cpus" in args
    with pytest.raises(RunnerError, match="does not match"):
        await runner.execute(handle, replace(spec, command=("different",)))
    with pytest.raises(RunnerError, match="without network"):
        await runner.create(replace(spec, profile=spec.profile.model_copy(update={"network": "restricted"})))
    with pytest.raises(RunnerError, match="configured maximum"):
        await runner.create(
            replace(
                spec,
                profile=spec.profile.model_copy(
                    update={"limits": spec.profile.limits.model_copy(update={"processes": 65})}
                ),
            )
        )


@pytest.mark.unit
async def test_reconciliation_removes_only_terminal_matching_attempts(monkeypatch):
    runner = PodmanRunner(ExecutionLimits())
    finished = request("example/image@sha256:" + "a" * 64)
    running = request("example/image@sha256:" + "a" * 64)

    def resource(spec):
        return {
            "Names": [f"aio-{spec.job_id.hex}-{spec.step_id.hex}-{spec.attempt_id.hex}-{spec.run_id.hex}"],
            "Labels": {
                "ai-optimizer.job": str(spec.job_id),
                "ai-optimizer.step": str(spec.step_id),
                "ai-optimizer.attempt": str(spec.attempt_id),
            },
        }

    control = AsyncMock(side_effect=[(0, json.dumps([resource(finished), resource(running)]).encode()), (0, b"")])
    monkeypatch.setattr(runner, "_control", control)
    query = AsyncMock(side_effect=[[("SUCCEEDED",)], [("RUNNING",)]])
    monkeypatch.setattr("server.app.automation.runners.local.execute_sql", query)
    assert await runner.reconcile(None) == 1
    assert control.await_count == 2
    assert control.await_args is not None
    assert control.await_args.args[-1] == resource(finished)["Names"][0]


@pytest.mark.integration
async def test_real_podman_sandbox():
    image = os.getenv("AIO_TEST_PODMAN_IMAGE")
    if not image:
        pytest.skip("Set AIO_TEST_PODMAN_IMAGE to a locally cached digest-pinned image")
    runner = PodmanRunner(ExecutionLimits())
    spec = request(image, ("/bin/sh", "-c", "id -u; test ! -w / && test ! -e /sys/class/net/eth0 && printf sandbox-ok"))
    handle = await runner.create(spec)
    try:
        result = await runner.execute(handle, spec)
        assert result.exit_code == 0
        assert b"65532" in result.logs and b"sandbox-ok" in result.logs
    finally:
        await runner.cleanup(handle)


@pytest.mark.integration
async def test_real_podman_enforces_output_and_timeout():
    image = os.getenv("AIO_TEST_PODMAN_IMAGE")
    if not image:
        pytest.skip("Set AIO_TEST_PODMAN_IMAGE to a locally cached digest-pinned image")
    runner = PodmanRunner(ExecutionLimits())
    for command, limit, error in (
        (("/bin/sh", "-c", "head -c 1200000 /dev/zero"), {"output_mb": 1}, RunnerError),
        (("/bin/sh", "-c", "sleep 30"), {"timeout_seconds": 1}, TimeoutError),
    ):
        spec = request(image, command)
        spec = replace(
            spec, profile=spec.profile.model_copy(update={"limits": spec.profile.limits.model_copy(update=limit)})
        )
        handle = await runner.create(spec)
        try:
            with pytest.raises(error):
                await runner.execute(handle, spec)
        finally:
            await runner.cleanup(handle)


@pytest.mark.integration
async def test_real_podman_enforces_process_limit():
    image = os.getenv("AIO_TEST_PODMAN_IMAGE")
    if not image:
        pytest.skip("Set AIO_TEST_PODMAN_IMAGE to a locally cached digest-pinned image")
    runner = PodmanRunner(ExecutionLimits())
    spec = request(image, ("/bin/sh", "-c", "cat /sys/fs/cgroup/pids.max"))
    spec = replace(
        spec,
        profile=spec.profile.model_copy(update={"limits": spec.profile.limits.model_copy(update={"processes": 4})}),
    )
    handle = await runner.create(spec)
    try:
        result = await runner.execute(handle, spec)
        assert result.exit_code == 0 and result.logs.strip() == b"4"
    finally:
        await runner.cleanup(handle)


@pytest.mark.integration
async def test_real_podman_reconciles_finished_resource(monkeypatch):
    image = os.getenv("AIO_TEST_PODMAN_IMAGE")
    if not image:
        pytest.skip("Set AIO_TEST_PODMAN_IMAGE to a locally cached digest-pinned image")
    runner = PodmanRunner(ExecutionLimits())
    spec = request(image)
    handle = await runner.create(spec)

    async def attempt_status(_conn, _sql, binds, **_kwargs):
        return [("SUCCEEDED",)] if binds["attempt_id"] == spec.attempt_id.bytes else []

    monkeypatch.setattr("server.app.automation.runners.local.execute_sql", attempt_status)
    try:
        assert await runner.reconcile(None) == 1
    finally:
        await runner.cleanup(handle)
