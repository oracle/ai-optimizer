"""Opt-in Kubernetes runner integration against an isolated, policy-enforcing cluster."""

import asyncio
import hashlib
import os
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import httpx
import oracledb
import pytest

from server.app.automation import jobs, repository, worker
from server.app.automation.job_schemas import JobSubmit
from server.app.automation.queue import decode_envelope, dequeue_queue
from server.app.automation.runners.base import RunnerError, RunnerOutputLimit, RunnerRequest
from server.app.automation.runners.file_artifacts import collect_text_artifacts
from server.app.automation.runners.kubernetes import KubernetesRunner
from server.app.automation.runners.python_guardrail import run_python_guardrail
from server.app.automation.schemas import (
    DefinitionCreate,
    DefinitionReference,
    ExecutionLimits,
    ExecutionProfileDefinition,
    TaskDefinition,
)
from server.app.core.settings import settings
from server.app.database.config import close_pool
from server.app.database.registry import init_core_database
from server.app.database.sql import execute_sql
from server.tests.conftest import make_core_db_config


@pytest.mark.integration
async def test_real_kubernetes_runner_and_network_policies():
    api = os.getenv("AIO_TEST_KUBE_API")
    if not api:
        pytest.skip("Requires a dedicated Kubernetes sandbox test cluster")
    token, ca, image, peer = (
        os.environ[key]
        for key in ("AIO_TEST_KUBE_TOKEN_FILE", "AIO_TEST_KUBE_CA_FILE", "AIO_TEST_KUBE_IMAGE", "AIO_TEST_KUBE_PEER_IP")
    )
    limits = ExecutionLimits(timeout_seconds=60, processes=64, output_mb=1)
    offline = KubernetesRunner(limits, "aio-offline", 64, "aio-sandbox-node", api_url=api, token_path=token, ca_path=ca)
    restricted = KubernetesRunner(
        limits, "aio-restricted", 64, "aio-sandbox-node", api_url=api, token_path=token, ca_path=ca
    )

    def make(network, command, stdin=b"{}"):
        profile = ExecutionProfileDefinition(
            kind="execution_profile", runner="kubernetes", image=image, network=network, limits=limits
        )
        return RunnerRequest(uuid4(), uuid4(), uuid4(), profile, command, stdin)

    async def run(runner, request):
        handle = await runner.create(request)
        try:
            return await runner.execute(handle, request)
        finally:
            await runner.cleanup(handle)

    identity = ("python3", "-c", "import os; print(os.getuid())")
    result = await run(offline, make("disabled", identity))
    assert result.exit_code == 0 and result.logs.splitlines() == [b"65532"]
    pid_test = (
        "python3",
        "-c",
        "import subprocess\nchildren=[]\ntry:\n"
        " for i in range(80): children.append(subprocess.Popen(['sleep','30']))\n"
        " print('not-limited')\nexcept OSError:\n print('limited')\nfinally:\n"
        " for child in children: child.terminate()\n for child in children: child.wait()",
    )
    assert (await run(offline, make("disabled", pid_test))).logs.strip() == b"limited"
    probe = (
        "python3",
        "-c",
        f"import socket; s=socket.create_connection(('{peer}',8080),timeout=3); print('connected')",
    )
    assert (await run(offline, make("disabled", probe))).exit_code != 0
    assert (await run(restricted, make("restricted", probe))).logs.strip() == b"connected"
    guard = make("disabled", ("placeholder",))
    assert (
        await run_python_guardrail(offline, guard, "def check(value): return {'passed': value['ok']}", {"ok": True})
    )["passed"]
    artifact = make("disabled", ("python3", "-c", "open('result.txt','w').write('hello'); print('{}')"))
    _output, _logs, files = await collect_text_artifacts(offline, artifact, ("result.txt",), 1024)
    assert files == [{"name": "result.txt", "content": "hello"}]
    escape = make("disabled", ("python3", "-c", "import os; os.symlink('/etc/passwd','leak'); print('{}')"))
    with pytest.raises(RunnerError):
        await collect_text_artifacts(offline, escape, ("leak",), 1024)
    excess = make("disabled", ("python3", "-c", "print('x'*1200000)"))
    with pytest.raises(RunnerOutputLimit):
        await run(offline, excess)
    timeout_request = make("disabled", ("python3", "-c", "import time; time.sleep(30)"))
    timeout_request = replace(
        timeout_request,
        profile=timeout_request.profile.model_copy(
            update={"limits": timeout_request.profile.limits.model_copy(update={"timeout_seconds": 3})}
        ),
    )
    with pytest.raises((TimeoutError, RunnerError)):
        await run(offline, timeout_request)
    cancelled = make("disabled", ("python3", "-c", "import time; time.sleep(30)"))
    handle = await offline.create(cancelled)
    task = asyncio.create_task(offline.execute(handle, cancelled))
    try:
        await asyncio.sleep(1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        await offline.cleanup(handle)


@pytest.mark.integration
@pytest.mark.db
async def test_real_oracle_job_kubernetes_saved_rerun(configure_db_env, monkeypatch):
    api = os.getenv("AIO_TEST_KUBE_API")
    if not api:
        pytest.skip("Requires a dedicated Kubernetes sandbox test cluster")
    del configure_db_env
    token_path = Path(os.environ["AIO_TEST_KUBE_TOKEN_FILE"])
    ca, image = os.environ["AIO_TEST_KUBE_CA_FILE"], os.environ["AIO_TEST_KUBE_IMAGE"]
    monkeypatch.setattr(
        KubernetesRunner,
        "_client",
        lambda _self: httpx.AsyncClient(
            base_url=api,
            verify=ca,
            headers={"Authorization": "Bearer " + token_path.read_text().strip()},
            timeout=30,
            trust_env=False,
        ),
    )
    monkeypatch.setattr(settings, "automation_kubernetes_runner_enabled", True)
    monkeypatch.setattr(settings, "automation_kubernetes_network_enforced", True)
    monkeypatch.setattr(settings, "automation_kubernetes_isolated_namespace", "aio-offline")
    monkeypatch.setattr(settings, "automation_kubernetes_node_label", "aio-sandbox-node")
    monkeypatch.setattr(settings, "automation_kubernetes_pod_pids_limit", 64)
    core = make_core_db_config()
    pool = await init_core_database(core)
    for module in (jobs, repository, worker):
        monkeypatch.setattr(module, "require_core_pool", lambda: pool)
    actor, created = uuid4(), []
    async with pool.acquire() as conn:
        await execute_sql(
            conn,
            "INSERT INTO aio_users (user_id, username, auth_source, database_username, role, status) "
            "VALUES (:id, :name, 'DATABASE_END_USER', :name, 'MEMBER', 'ACTIVE')",
            {"id": actor.bytes, "name": f"KUBE_{actor.hex[:20].upper()}"},
        )
        await conn.commit()
    try:
        profile = await repository.create_definition(
            DefinitionCreate(
                name=f"Kubernetes profile {actor.hex[:8]}",
                spec=ExecutionProfileDefinition(kind="execution_profile", runner="kubernetes", image=image),
            ),
            actor,
        )
        created.append(profile.definition_id)
        task = await repository.create_definition(
            DefinitionCreate(
                name=f"Kubernetes task {actor.hex[:8]}",
                spec=TaskDefinition(
                    kind="task",
                    execution_profile=DefinitionReference(definition_id=profile.definition_id, revision=1),
                    sandbox_command=(
                        "python3",
                        "-c",
                        "import sys; open('out.txt','w').write('data'); "
                        "print('running',file=sys.stderr); print('{\"result\":\"ok\"}')",
                    ),
                    sandbox_artifacts=("out.txt",),
                    input_schema={"type": "object", "properties": {}},
                    output_schema={"type": "object", "properties": {"result": {"type": "string"}}},
                    instruction_template="Run",
                    expected_output="JSON",
                ),
            ),
            actor,
        )
        created.append(task.definition_id)
        roles = frozenset({"member"})
        first = await jobs.submit_job(JobSubmit(target_definition_id=task.definition_id, input={}), actor, roles)

        async def process(job_id):
            async with pool.acquire() as conn:
                conn.autocommit = False
                message = await dequeue_queue(conn, oracledb.DEQ_NO_WAIT).deqone()
                assert message is not None and isinstance(message.payload, bytes)
                await worker.AutomationWorker(concurrency=1).process_message(
                    conn, decode_envelope(message.payload), bytes(message.msgid)
                )
            completed = await jobs.get_job(job_id, actor, is_admin=False)
            assert completed.status == "SUCCEEDED" and completed.output == {"result": "ok"}
            assert any(
                event.event_type == "SANDBOX_LOG" and "running" in event.payload["content"]
                for event in await jobs.list_events(job_id, actor, is_admin=False)
            )
            artifacts = await jobs.list_artifacts(job_id, actor, is_admin=False)
            output_artifact = next(item for item in artifacts if item.name == "out.txt")
            assert output_artifact.attempt_id == completed.attempts[0].attempt_id
            assert output_artifact.sha256 == hashlib.sha256(b"data").hexdigest()
            return completed

        first = await process(first.job_id)
        second = await jobs.rerun_job(first.job_id, actor, roles)
        second = await process(second.job_id)
        assert first.execution_snapshot == second.execution_snapshot
        assert first.execution_snapshot["tasks"]["task"]["resolved_profile"]["spec"]["image"] == image
    finally:
        async with pool.acquire() as conn:
            await execute_sql(conn, "DELETE FROM aio_jobs WHERE submitted_by_user_id=:id", {"id": actor.bytes})
            for definition_id in reversed(created):
                await execute_sql(conn, "DELETE FROM aio_definitions WHERE definition_id=:id", {"id": definition_id})
            await execute_sql(conn, "DELETE FROM aio_users WHERE user_id=:id", {"id": actor.bytes})
            await conn.commit()
        await close_pool(pool)
