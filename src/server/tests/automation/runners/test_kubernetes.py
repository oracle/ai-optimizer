"""Kubernetes Job sandbox contracts without a live cluster."""

import base64
import json
import subprocess
import sys
from uuid import uuid4

import httpx
import pytest

from server.app.automation.runners.base import RunnerError, RunnerRequest
from server.app.automation.runners.config import configured_runner
from server.app.automation.runners.kubernetes import _WRAPPER, KubernetesRunner
from server.app.automation.schemas import ExecutionLimits, ExecutionProfileDefinition
from server.app.core.settings import settings


@pytest.mark.unit
async def test_job_security_output_and_cleanup(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        if request.method == "POST" and request.url.path.endswith("/jobs"):
            return httpx.Response(201, json={"metadata": {"uid": "job-uid"}})
        if request.url.path.endswith("/pods"):
            return httpx.Response(
                200, json={"items": [{"metadata": {"name": "test-pod"}, "status": {"phase": "Running"}}]}
            )
        if request.url.path.endswith("/log"):
            frames = [
                {"stream": "stdout", "data": base64.b64encode(b'{"ok":true}').decode()},
                {"stream": "stderr", "data": base64.b64encode(b"diagnostic").decode()},
                {"exit": 0},
            ]
            return httpx.Response(200, content="\n".join(json.dumps(frame) for frame in frames))
        return httpx.Response(200, json={})

    runner = KubernetesRunner(ExecutionLimits(), "sandbox", 32, "sandbox-node")
    monkeypatch.setattr(
        runner, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://kube")
    )
    profile = ExecutionProfileDefinition(
        kind="execution_profile", image="example/image@sha256:" + "a" * 64, runner="kubernetes"
    )
    request = RunnerRequest(uuid4(), uuid4(), uuid4(), profile, ("python3", "-c", "print(1)"), b"input")
    handle = await runner.create(request)
    secret = json.loads(requests[1].content)
    assert secret["metadata"]["ownerReferences"][0]["uid"] == "job-uid"
    manifest = runner.job_spec(handle, request)
    pod = manifest["spec"]["template"]["spec"]
    assert not pod["automountServiceAccountToken"] and pod["nodeSelector"] == {"sandbox-node": "true"}
    assert pod["securityContext"]["runAsNonRoot"]
    assert pod["containers"][0]["securityContext"]["capabilities"]["drop"] == ["ALL"]
    assert pod["containers"][0]["securityContext"]["readOnlyRootFilesystem"]
    result = await runner.execute(handle, request)
    assert result.exit_code == 0 and result.logs == b'{"ok":true}' and result.stderr == b"diagnostic"
    await runner.cleanup(handle)
    assert [item.method for item in requests] == ["POST", "POST", "GET", "GET", "DELETE", "DELETE"]


@pytest.mark.unit
async def test_job_rejects_unenforceable_process_limit():
    runner = KubernetesRunner(ExecutionLimits(), "sandbox", 65, "sandbox-node")
    profile = ExecutionProfileDefinition(
        kind="execution_profile", image="example/image@sha256:" + "a" * 64, runner="kubernetes"
    )
    request = RunnerRequest(uuid4(), uuid4(), uuid4(), profile, ("true",))
    with pytest.raises(RunnerError, match="process limit"):
        await runner.create(request)


@pytest.mark.unit
async def test_job_creation_failure_removes_job(monkeypatch):
    calls = []

    def handler(request):
        calls.append(request)
        if request.method == "POST" and request.url.path.endswith("/jobs"):
            return httpx.Response(201, json={"metadata": {"uid": "job-uid"}})
        if request.method == "POST" and request.url.path.endswith("/secrets"):
            return httpx.Response(403)
        return httpx.Response(200, json={})

    runner = KubernetesRunner(ExecutionLimits(), "sandbox", 32, "sandbox-node")
    monkeypatch.setattr(
        runner, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://kube")
    )
    profile = ExecutionProfileDefinition(
        kind="execution_profile", image="example/image@sha256:" + "a" * 64, runner="kubernetes"
    )
    with pytest.raises(httpx.HTTPStatusError):
        await runner.create(RunnerRequest(uuid4(), uuid4(), uuid4(), profile, ("true",)))
    assert calls[-1].method == "DELETE" and "/jobs/" in calls[-1].url.path


@pytest.mark.unit
def test_restricted_network_uses_a_distinct_operator_namespace(monkeypatch):
    monkeypatch.setattr(settings, "automation_kubernetes_runner_enabled", True)
    monkeypatch.setattr(settings, "automation_kubernetes_network_enforced", True)
    monkeypatch.setattr(settings, "automation_kubernetes_isolated_namespace", "sandbox-offline")
    monkeypatch.setattr(settings, "automation_kubernetes_restricted_namespace", "sandbox-restricted")
    monkeypatch.setattr(settings, "automation_kubernetes_pod_pids_limit", 32)
    monkeypatch.setattr(settings, "automation_kubernetes_node_label", "sandbox-node")
    profile = ExecutionProfileDefinition(
        kind="execution_profile", image="example/image@sha256:" + "a" * 64, runner="kubernetes", network="restricted"
    )
    runner = configured_runner(profile)
    assert isinstance(runner, KubernetesRunner) and runner.namespace == "sandbox-restricted"
    monkeypatch.setattr(settings, "automation_kubernetes_restricted_namespace", "sandbox-offline")
    with pytest.raises(RunnerError, match="must differ"):
        configured_runner(profile)


@pytest.mark.unit
def test_container_wrapper_frames_stdout_stderr_and_exit(tmp_path):
    payload = tmp_path / "request.json"
    payload.write_text(
        json.dumps(
            {
                "command": [
                    sys.executable,
                    "-c",
                    "import sys; print(sys.stdin.read()); print('error', file=sys.stderr)",
                ],
                "stdin": base64.b64encode(b"hello").decode(),
                "output_limit": 1024,
            }
        )
    )
    wrapper = _WRAPPER.replace("/aio-input/request.json", str(payload)).replace("/workspace", str(tmp_path))
    completed = subprocess.run(
        [sys.executable, "-I", "-c", wrapper], capture_output=True, text=True, timeout=10, check=True
    )
    frames = [json.loads(line) for line in completed.stdout.splitlines()]
    assert any(frame.get("stream") == "stdout" and base64.b64decode(frame["data"]) == b"hello\n" for frame in frames)
    assert any(frame.get("stream") == "stderr" and base64.b64decode(frame["data"]) == b"error\n" for frame in frames)
    assert frames[-1] == {"exit": 0}
    request = json.loads(payload.read_text())
    request["output_limit"] = 1
    payload.write_text(json.dumps(request))
    rejected = subprocess.run(
        [sys.executable, "-I", "-c", wrapper], capture_output=True, text=True, timeout=10, check=False
    )
    assert rejected.returncode != 0 and any(
        json.loads(line).get("error") == "output_limit" for line in rejected.stdout.splitlines()
    )


async def test_reconcile_only_removes_terminal_attempts(monkeypatch):
    from unittest.mock import AsyncMock

    job, step, finished, running = uuid4(), uuid4(), uuid4(), uuid4()

    def resource(attempt):
        return {
            "metadata": {
                "name": "aio-sandbox-" + uuid4().hex,
                "labels": {
                    "aio-job": job.hex,
                    "aio-step": step.hex,
                    "aio-attempt": attempt.hex,
                },
            }
        }

    resources = [resource(finished), resource(running)]
    runner = KubernetesRunner(ExecutionLimits(), "sandbox", 32, "sandbox-node")
    monkeypatch.setattr(
        runner,
        "_client",
        lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _request: httpx.Response(200, json={"items": resources})),
            base_url="https://kube",
        ),
    )
    monkeypatch.setattr(
        "server.app.automation.runners.kubernetes.execute_sql",
        AsyncMock(side_effect=[[("SUCCEEDED",)], [("RUNNING",)]]),
    )
    cleanup = AsyncMock()
    monkeypatch.setattr(runner, "cleanup", cleanup)
    assert await runner.reconcile(None) == 1
    cleanup.assert_awaited_once_with(resources[0]["metadata"]["name"])
