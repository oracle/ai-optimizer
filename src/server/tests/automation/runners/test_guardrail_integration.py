"""Real Oracle queue and Podman guardrail execution."""

import os
from unittest.mock import AsyncMock
from uuid import uuid4

import oracledb
import pytest

from server.app.automation import execution, jobs, repository, worker
from server.app.automation.job_schemas import JobSubmit
from server.app.automation.queue import decode_envelope, dequeue_queue
from server.app.automation.schemas import (
    AgentDefinition,
    DefinitionCreate,
    DefinitionReference,
    ExecutionProfileDefinition,
    GuardrailAttachment,
    GuardrailDefinition,
    ModelBinding,
    PythonGuardrailConfig,
    TaskDefinition,
)
from server.app.core.settings import settings
from server.app.database.config import close_pool
from server.app.database.registry import init_core_database
from server.app.database.sql import execute_sql
from server.app.models.schemas import ModelConfig
from server.tests.conftest import make_core_db_config


@pytest.mark.integration
@pytest.mark.db
async def test_job_runs_pinned_python_guardrail(configure_db_env, monkeypatch):
    image = os.getenv("AIO_TEST_PYTHON_IMAGE")
    if not image:
        pytest.skip("Set AIO_TEST_PYTHON_IMAGE to a locally cached Python image")
    del configure_db_env
    config = make_core_db_config()
    pool = await init_core_database(config)
    monkeypatch.setattr(settings, "automation_local_runner_enabled", True)
    monkeypatch.setattr(
        settings,
        "model_configs",
        [ModelConfig(type="ll", provider="openai", id="sandbox-test-model", enabled=True, status="available")],
    )
    for module in (jobs, repository, worker):
        monkeypatch.setattr(module, "require_core_pool", lambda: pool)
    monkeypatch.setattr(execution, "_invoke_model", AsyncMock(return_value=('{"answer":"ok"}', None)))
    actor = uuid4()
    created = []
    async with pool.acquire() as conn:
        await execute_sql(
            conn,
            "INSERT INTO aio_users (user_id, username, auth_source, database_username, role, status) "
            "VALUES (:id, :name, 'DATABASE_END_USER', :name, 'MEMBER', 'ACTIVE')",
            {"id": actor.bytes, "name": f"SBOX_{actor.hex[:20].upper()}"},
        )
        await conn.commit()
    try:

        async def add(name, spec):
            definition = await repository.create_definition(
                DefinitionCreate(name=f"{name} {actor.hex[:8]}", spec=spec), actor
            )
            created.append(definition.definition_id)
            return DefinitionReference(definition_id=definition.definition_id, revision=1)

        agent = await add("Sandbox agent", AgentDefinition(kind="agent", role="Worker", instructions="Return JSON"))
        profile = await add(
            "Sandbox profile", ExecutionProfileDefinition(kind="execution_profile", image=image, runner="local")
        )
        guardrail = await add(
            "Sandbox guardrail",
            GuardrailDefinition(
                kind="guardrail",
                mode="python",
                execution_profile=profile,
                configuration=PythonGuardrailConfig(
                    code='def check(value): return {"passed": value["answer"] == "ok"}'
                ),
            ),
        )
        task = await add(
            "Sandbox task",
            TaskDefinition(
                kind="task",
                agent=agent,
                model=ModelBinding(provider="openai", id="sandbox-test-model"),
                input_schema={"type": "object", "properties": {}},
                instruction_template="Answer",
                expected_output="JSON",
                output_schema={"type": "object", "properties": {"answer": {"type": "string"}}},
                guardrails=(GuardrailAttachment(guardrail=guardrail, placement="output"),),
            ),
        )
        submitted = await jobs.submit_job(
            JobSubmit(target_definition_id=task.definition_id, input={}), actor, frozenset({"member"})
        )
        async with pool.acquire() as conn:
            conn.autocommit = False
            message = await dequeue_queue(conn, oracledb.DEQ_NO_WAIT).deqone()
            assert message is not None and isinstance(message.payload, bytes)
            await worker.AutomationWorker(concurrency=1).process_message(
                conn, decode_envelope(message.payload), bytes(message.msgid)
            )
        completed = await jobs.get_job(submitted.job_id, actor, is_admin=False)
        assert completed.status == "SUCCEEDED" and completed.output == {"answer": "ok"}
        events = await jobs.list_events(submitted.job_id, actor, is_admin=False)
        assert any(event.event_type == "GUARDRAIL_RESULT" and event.payload["passed"] for event in events)
        sandbox_task = await add(
            "Sandbox command",
            TaskDefinition(
                kind="task",
                execution_profile=profile,
                sandbox_command=(
                    "python3",
                    "-c",
                    "import json,sys; v=json.load(sys.stdin); open('result.txt','w').write('artifact data'); "
                    "open('empty.txt','w').close(); "
                    "print('job log', file=sys.stderr); print(json.dumps(v))",
                ),
                sandbox_artifacts=("result.txt", "empty.txt"),
                input_schema={"type": "object", "properties": {"answer": {"type": "string"}}},
                instruction_template="Process input",
                expected_output="JSON",
                output_schema={"type": "object", "properties": {"answer": {"type": "string"}}},
            ),
        )
        sandbox_job = await jobs.submit_job(
            JobSubmit(target_definition_id=sandbox_task.definition_id, input={"answer": "sandbox"}),
            actor,
            frozenset({"member"}),
        )
        async with pool.acquire() as conn:
            conn.autocommit = False
            message = await dequeue_queue(conn, oracledb.DEQ_NO_WAIT).deqone()
            assert message is not None and isinstance(message.payload, bytes)
            await worker.AutomationWorker(concurrency=1).process_message(
                conn, decode_envelope(message.payload), bytes(message.msgid)
            )
        sandbox_done = await jobs.get_job(sandbox_job.job_id, actor, is_admin=False)
        assert sandbox_done.status == "SUCCEEDED" and sandbox_done.output == {"answer": "sandbox"}
        sandbox_events = await jobs.list_events(sandbox_job.job_id, actor, is_admin=False)
        assert any(
            event.event_type == "SANDBOX_LOG" and "job log" in event.payload["content"] for event in sandbox_events
        )
        artifacts = await jobs.list_artifacts(sandbox_job.job_id, actor, is_admin=False)
        assert any(artifact.name.endswith(".log") for artifact in artifacts)
        assert any(artifact.name == "result.txt" for artifact in artifacts)
        assert any(artifact.name == "empty.txt" and artifact.size_bytes == 0 for artifact in artifacts)
    finally:
        async with pool.acquire() as conn:
            await execute_sql(conn, "DELETE FROM aio_jobs WHERE submitted_by_user_id = :id", {"id": actor.bytes})
            for definition_id in reversed(created):
                await execute_sql(conn, "DELETE FROM aio_definitions WHERE definition_id = :id", {"id": definition_id})
            await execute_sql(conn, "DELETE FROM aio_users WHERE user_id = :id", {"id": actor.bytes})
            await conn.commit()
        await close_pool(pool)
