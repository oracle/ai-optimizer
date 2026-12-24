"""Real Oracle integration tests for TXEventQ-backed automation jobs."""

import asyncio
import os
import sys
from typing import cast
from uuid import uuid4

import oracledb
import pytest
from langchain_core.messages import AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk

from server.app.agent_memory.lifecycle import close_agent_memory, initialize_agent_memory
from server.app.agent_memory.repository import delete_user_memory_state
from server.app.agent_memory.schemas import DEFAULT_MEMORY_STORE_ID
from server.app.agent_memory.service import get_agent_memory_service
from server.app.automation import jobs, notifications, repository
from server.app.automation import worker as worker_module
from server.app.automation.execution import ExecutionResult, execute_frozen_step
from server.app.automation.job_schemas import JobSubmit, QueueEnvelope
from server.app.automation.queue import EXCEPTION_QUEUE, decode_envelope, dequeue_queue, enqueue_work
from server.app.automation.schemas import (
    AgentDefinition,
    AgentMemoryBinding,
    DefinitionCreate,
    DefinitionReference,
    DefinitionUpdate,
    EvaluationDefinition,
    ExactMetric,
    GuardrailAttachment,
    GuardrailDefinition,
    ModelBinding,
    PipelineDefinition,
    PipelineEdge,
    PipelineNode,
    RequiredFieldsGuardrailConfig,
    RetryPolicy,
    TaskDefinition,
)
from server.app.automation.worker import AutomationWorker
from server.app.core.settings import settings
from server.app.database.config import close_pool
from server.app.database.registry import init_core_database
from server.app.database.sql import execute_sql
from server.app.models.schemas import ModelConfig
from server.app.runtime.langgraph.adapters.litellm import OracleChatLiteLLM
from server.tests.conftest import make_core_db_config
from tests.oracle import TEST_DB_CONFIG


@pytest.mark.integration
@pytest.mark.db
async def test_pipeline_submission_and_worker_fanout_are_transactional(configure_db_env, monkeypatch):
    """Submission, dequeue ownership, results, fan-out, and history use real Oracle."""
    del configure_db_env
    config = make_core_db_config()
    pool = await init_core_database(config)
    monkeypatch.setattr(settings, "database_configs", [config])
    await initialize_agent_memory(config, [], [])
    monkeypatch.setattr(repository, "require_core_pool", lambda: pool)
    monkeypatch.setattr(jobs, "require_core_pool", lambda: pool)
    monkeypatch.setattr(worker_module, "require_core_pool", lambda: pool)
    monkeypatch.setattr(notifications, "require_core_pool", lambda: pool)
    actor = uuid4()
    created_ids: list[str] = []
    original_models = settings.model_configs
    settings.model_configs = [
        ModelConfig(
            type="ll",
            provider="openai",
            id="automation-integration-model",
            enabled=True,
            status="available",
        )
    ]

    async with pool.acquire() as conn:
        await execute_sql(
            conn,
            """
            INSERT INTO aio_users
                (user_id, username, auth_source, database_username, role, status)
            VALUES
                (:user_id, :username, 'DATABASE_END_USER', :username, 'MEMBER', 'ACTIVE')
            """,
            binds={"user_id": actor.bytes, "username": f"JOB_{actor.hex[:20].upper()}"},
            ignored_error_codes=frozenset(),
        )
        await conn.commit()

    try:
        agent = await repository.create_definition(
            DefinitionCreate(
                name=f"Job agent {actor.hex[:8]}",
                spec=AgentDefinition(kind="agent", role="Worker", instructions="Return structured output."),
            ),
            actor,
        )
        created_ids.append(agent.definition_id)
        evaluation = await repository.create_definition(
            DefinitionCreate(
                name=f"Job evaluation {actor.hex[:8]}",
                spec=EvaluationDefinition(
                    kind="evaluation",
                    metrics=(
                        ExactMetric(type="exact", expected_field="question", actual_field="answer"),
                        ExactMetric(type="exact", expected_field="missing", actual_field="answer"),
                    ),
                ),
            ),
            actor,
        )
        created_ids.append(evaluation.definition_id)

        async def create_task(name: str, input_name: str, output_name: str):
            detail = await repository.create_definition(
                DefinitionCreate(
                    name=f"{name} {actor.hex[:8]}",
                    spec=TaskDefinition(
                        kind="task",
                        agent=DefinitionReference(definition_id=agent.definition_id, revision=1),
                        input_schema={
                            "type": "object",
                            "properties": {input_name: {"type": "string"}},
                            "required": [input_name],
                        },
                        instruction_template=f"Process {{{{ {input_name} }}}}",
                        expected_output="Structured text",
                        output_schema={
                            "type": "object",
                            "properties": {output_name: {"type": "string"}},
                            "required": [output_name],
                        },
                        model=ModelBinding(provider="openai", id="automation-integration-model"),
                        agent_memory=(
                            (AgentMemoryBinding(memory_store_id=DEFAULT_MEMORY_STORE_ID, access="read_write"),)
                            if name == "First task"
                            else ()
                        ),
                        evaluations=(
                            (DefinitionReference(definition_id=evaluation.definition_id, revision=1),)
                            if name == "First task"
                            else ()
                        ),
                    ),
                ),
                actor,
            )
            created_ids.append(detail.definition_id)
            return detail

        first = await create_task("First task", "question", "answer")
        second = await create_task("Second task", "source", "final")
        pipeline = await repository.create_definition(
            DefinitionCreate(
                name=f"Job pipeline {actor.hex[:8]}",
                spec=PipelineDefinition(
                    kind="pipeline",
                    input_schema={
                        "type": "object",
                        "properties": {"question": {"type": "string"}},
                        "required": ["question"],
                    },
                    nodes=(
                        PipelineNode(
                            name="first",
                            task=DefinitionReference(definition_id=first.definition_id, revision=1),
                        ),
                        PipelineNode(
                            name="second",
                            task=DefinitionReference(definition_id=second.definition_id, revision=1),
                        ),
                    ),
                    edges=(
                        PipelineEdge(
                            source="$input",
                            source_output="question",
                            target="first",
                            target_input="question",
                        ),
                        PipelineEdge(
                            source="first",
                            source_output="answer",
                            target="second",
                            target_input="source",
                        ),
                    ),
                    outputs={"result": "second.final"},
                ),
            ),
            actor,
        )
        created_ids.append(pipeline.definition_id)

        job = await jobs.submit_job(
            JobSubmit(
                target_definition_id=pipeline.definition_id, input={"question": "why"}, notify_states=("SUCCEEDED",)
            ),
            actor,
            frozenset({"member"}),
        )
        assert job.status == "QUEUED"
        assert [step.status for step in job.steps] == ["QUEUED", "WAITING"]
        schedule_id = uuid4()
        async with pool.acquire() as conn:
            await execute_sql(
                conn,
                "INSERT INTO aio_schedules (schedule_id, owner_user_id, name, target_definition_id, target_revision, "
                "cron_expression, timezone, input, misfire_policy, next_run_at, notify_states) "
                "VALUES (:id, :owner, 'test', :target, 1, '* * * * *', 'UTC', :input, 'skip', SYSTIMESTAMP, :states)",
                {
                    "id": schedule_id.bytes,
                    "owner": actor.bytes,
                    "target": pipeline.definition_id,
                    "input": {"question": "why"},
                    "states": ["SUCCEEDED"],
                },
                input_sizes={"input": oracledb.DB_TYPE_JSON, "states": oracledb.DB_TYPE_JSON},
                ignored_error_codes=frozenset(),
            )
            await execute_sql(
                conn,
                "INSERT INTO aio_schedule_fires (schedule_id, scheduled_for, job_id) "
                "VALUES (:id, SYS_EXTRACT_UTC(SYSTIMESTAMP), :job)",
                {"id": schedule_id.bytes, "job": job.job_id.bytes},
                ignored_error_codes=frozenset(),
            )
            await conn.commit()

        async def execute(_snapshot, node_name, step_input):
            if node_name == "first":
                assert step_input == {"question": "why"}
                return ExecutionResult(output={"answer": "because"}, text='{"answer":"because"}')
            assert step_input == {"source": "because"}
            return ExecutionResult(output={"final": "done"}, text='{"final":"done"}')

        monkeypatch.setattr(worker_module, "execute_frozen_step", execute)
        for expected_node in ("first", "second", "evaluation"):
            worker = AutomationWorker(worker_id=f"integration-worker-{expected_node}", concurrency=1)
            async with pool.acquire() as conn:
                previous_autocommit = conn.autocommit
                conn.autocommit = False
                try:
                    if expected_node == "evaluation":
                        assert await dequeue_queue(conn, oracledb.DEQ_NO_WAIT).deqone() is None
                    message = await dequeue_queue(
                        conn, oracledb.DEQ_NO_WAIT, evaluation=expected_node == "evaluation"
                    ).deqone()
                    assert message is not None
                    assert isinstance(message.payload, bytes)
                    envelope = decode_envelope(message.payload)
                    await worker.process_message(conn, envelope, bytes(message.msgid))
                finally:
                    conn.autocommit = previous_autocommit

        completed = await jobs.get_job(job.job_id, actor, is_admin=False)
        assert completed.status == "SUCCEEDED"
        notices = await notifications.list_notifications(actor)
        assert notices.unread_count == 1 and notices.items[0].job_id == job.job_id
        assert (await notifications.list_notifications(uuid4())).items == ()
        with pytest.raises(notifications.NotificationNotFoundError):
            await notifications.mark_read(notices.items[0].notification_id, uuid4())
        await notifications.mark_read(notices.items[0].notification_id, actor)
        assert (await notifications.list_notifications(actor)).unread_count == 0
        assert completed.output == {"result": "done"}
        assert [step.status for step in completed.steps] == ["SUCCEEDED", "SUCCEEDED"]
        assert [attempt.status for attempt in completed.attempts] == ["SUCCEEDED", "SUCCEEDED"]
        first_step = next(step for step in completed.steps if step.node_name == "first")
        memory_service = get_agent_memory_service()
        memory_scope = await memory_service.resolve_job_scope(
            actor, DEFAULT_MEMORY_STORE_ID, step_id=first_step.step_id
        )
        assert len(await memory_service.load_visible_history(memory_scope)) == 2
        assert len(await jobs.list_artifacts(job.job_id, actor, is_admin=False)) == 2
        events = await jobs.list_events(job.job_id, actor, is_admin=False)
        assert [event.event_type for event in events].count("STEP_QUEUED") == 2
        assert any(event.event_type == "JOB_SUCCEEDED" for event in events)
        evaluation_event = next(event for event in events if event.event_type == "EVALUATION_COMPLETED")
        assert evaluation_event.payload["report"]["metrics"][0]["passed"] is False
        assert evaluation_event.payload["report"]["metrics"][1]["status"] == "ERROR"
        assert evaluation_event.payload["status"] == "FAILED"
        assert "test-token" not in str(completed.execution_snapshot)
        with pytest.raises(jobs.JobNotFoundError):
            await jobs.get_job(job.job_id, uuid4(), is_admin=False)
        assert (await jobs.get_job(job.job_id, uuid4(), is_admin=True)).job_id == job.job_id

        first_step_id = next(step.step_id for step in completed.steps if step.node_name == "first")
        async with pool.acquire() as conn:
            previous_autocommit = conn.autocommit
            conn.autocommit = False
            try:
                await enqueue_work(conn, QueueEnvelope(job_id=job.job_id, step_id=first_step_id))
                await conn.commit()
            finally:
                conn.autocommit = previous_autocommit
        async with pool.acquire() as conn:
            previous_autocommit = conn.autocommit
            conn.autocommit = False
            try:
                duplicate = await dequeue_queue(conn, oracledb.DEQ_NO_WAIT).deqone()
                assert duplicate is not None
                assert isinstance(duplicate.payload, bytes)
                worker = AutomationWorker(worker_id="integration-worker-duplicate", concurrency=1)
                await worker.process_message(conn, decode_envelope(duplicate.payload), bytes(duplicate.msgid))
            finally:
                conn.autocommit = previous_autocommit
        unchanged = await jobs.get_job(job.job_id, actor, is_admin=False)
        assert unchanged.output == {"result": "done"}
        assert len(unchanged.attempts) == 2
        async with pool.acquire() as conn:
            availability = await jobs.worker_availability(conn)
        assert availability.exception_messages == 0

        cancellable_agent = await repository.create_definition(
            DefinitionCreate(
                name=f"Cancellable agent {actor.hex[:8]}",
                spec=AgentDefinition(
                    kind="agent",
                    role="Worker",
                    instructions="Answer clearly.",
                    default_model=ModelBinding(provider="openai", id="automation-integration-model"),
                ),
            ),
            actor,
        )
        created_ids.append(cancellable_agent.definition_id)
        cancelled = await jobs.submit_job(
            JobSubmit(target_definition_id=cancellable_agent.definition_id, input={"prompt": "stop"}),
            actor,
            frozenset({"member"}),
        )
        cancelled = await jobs.cancel_job(cancelled.job_id, actor, is_admin=False)
        assert cancelled.status == "CANCELLED"
        async with pool.acquire() as conn:
            previous_autocommit = conn.autocommit
            conn.autocommit = False
            try:
                cancelled_message = await dequeue_queue(conn, oracledb.DEQ_NO_WAIT).deqone()
                assert cancelled_message is not None
                assert isinstance(cancelled_message.payload, bytes)
                worker = AutomationWorker(worker_id="integration-worker-cancelled", concurrency=1)
                await worker.process_message(
                    conn,
                    decode_envelope(cancelled_message.payload),
                    bytes(cancelled_message.msgid),
                )
            finally:
                conn.autocommit = previous_autocommit
        cancelled = await jobs.get_job(cancelled.job_id, actor, is_admin=False)
        assert cancelled.status == "CANCELLED"
        assert cancelled.attempts == ()

        draft = JobSubmit(target_definition_id=cancellable_agent.definition_id, input={"prompt": "test"})
        roles = frozenset({"member"})

        async def process_next(wait=5):
            async with pool.acquire() as conn:
                conn.autocommit = False
                try:
                    message = await dequeue_queue(conn, wait).deqone()
                    assert message is not None and isinstance(message.payload, bytes)
                    await AutomationWorker(concurrency=1).process_message(
                        conn, decode_envelope(message.payload), bytes(message.msgid)
                    )
                finally:
                    await conn.rollback()
                    conn.autocommit = True

        updated = await repository.update_definition(
            cancellable_agent.definition_id,
            DefinitionUpdate(
                observed_revision=1,
                name=cancellable_agent.name,
                spec=cancellable_agent.revision.spec.model_copy(update={"instructions": "Revised instructions."}),
            ),
            actor,
        )
        current = await jobs.rerun_job(cancelled.job_id, actor, roles, use_current_revision=True)
        assert current.target_revision == updated.current_revision == 2

        async def respond(_self, messages, **_kwargs):
            assert "Revised instructions." in str(messages[-1].content)
            yield ChatGenerationChunk(message=AIMessageChunk(content="revised result"))

        monkeypatch.setattr(worker_module, "execute_frozen_step", execute_frozen_step)
        monkeypatch.setattr(OracleChatLiteLLM, "_astream", respond)
        await process_next()
        current = await jobs.get_job(current.job_id, actor, is_admin=False)
        assert current.output == {"output": "revised result"}

        await repository.archive_definition(cancellable_agent.definition_id, actor)
        with pytest.raises(jobs.JobSubmissionError, match="disabled or archived"):
            await jobs.submit_job(draft, actor, roles)
        with pytest.raises(jobs.JobSubmissionError, match="disabled or archived"):
            await jobs.rerun_job(cancelled.job_id, actor, roles, use_current_revision=True)
        with pytest.raises(jobs.JobNotFoundError):
            await jobs.rerun_job(cancelled.job_id, uuid4(), roles)

        async def set_user_status(status):
            async with pool.acquire() as conn:
                await execute_sql(
                    conn,
                    "UPDATE aio_users SET status = :status WHERE user_id = :id",
                    {"status": status, "id": actor.bytes},
                )
                await conn.commit()

        async def check_running_job(action):
            started = asyncio.Event()
            release = asyncio.Event()
            model_cancelled = asyncio.Event()

            async def invoke(_self, _messages, **_kwargs):
                started.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    model_cancelled.set()
                    raise
                yield ChatGenerationChunk(message=AIMessageChunk(content="done"))

            monkeypatch.setattr(worker_module, "execute_frozen_step", execute_frozen_step)
            monkeypatch.setattr(OracleChatLiteLLM, "_astream", invoke)
            rerun = await jobs.rerun_job(cancelled.job_id, actor, roles)
            assert rerun.execution_snapshot == cancelled.execution_snapshot
            assert rerun.rerun_of_job_id == cancelled.job_id
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(process_next())
                await asyncio.wait_for(started.wait(), timeout=10)
                if action == "cancel":
                    await jobs.cancel_job(rerun.job_id, actor, is_admin=False)
                else:
                    await set_user_status("DISABLED")
                    release.set()
            result = await jobs.get_job(rerun.job_id, actor, is_admin=False)
            assert result.output is None
            if action == "cancel":
                assert model_cancelled.is_set()
                assert result.status == "CANCELLED"
                assert result.attempts[0].status == "CANCELLED"
            else:
                assert result.status == "FAILED"
                assert result.error and result.error["category"] == "AUTHORIZATION"

        await check_running_job("cancel")
        await check_running_job("disable")
        denied = await jobs.rerun_job(cancelled.job_id, actor, roles)
        await process_next()
        denied = await jobs.get_job(denied.job_id, actor, is_admin=False)
        assert denied.status == "FAILED"
        assert denied.attempts == ()
        await set_user_status("ACTIVE")

        guardrail = await repository.create_definition(
            DefinitionCreate(
                name=f"Required output {actor.hex[:8]}",
                spec=GuardrailDefinition(
                    kind="guardrail",
                    mode="required_fields",
                    configuration=RequiredFieldsGuardrailConfig(fields=("missing",)),
                ),
            ),
            actor,
        )
        created_ids.append(guardrail.definition_id)
        guarded = await repository.create_definition(
            DefinitionCreate(
                name=f"Guarded task {actor.hex[:8]}",
                spec=TaskDefinition(
                    kind="task",
                    agent=DefinitionReference(definition_id=agent.definition_id, revision=1),
                    input_schema={"type": "object", "properties": {}},
                    instruction_template="Respond",
                    expected_output="Object",
                    output_schema={"type": "object", "properties": {"answer": {"type": "string"}}},
                    model=ModelBinding(provider="openai", id="automation-integration-model"),
                    guardrails=(
                        GuardrailAttachment(
                            guardrail=DefinitionReference(definition_id=guardrail.definition_id, revision=1),
                            placement="output",
                        ),
                    ),
                    retry=RetryPolicy(
                        max_retries=1,
                        initial_backoff_seconds=0,
                        max_backoff_seconds=0,
                        retryable_categories=("GUARDRAIL_REJECTED",),
                    ),
                ),
            ),
            actor,
        )
        created_ids.append(guarded.definition_id)
        guard_job = await jobs.submit_job(JobSubmit(target_definition_id=guarded.definition_id, input={}), actor, roles)

        async def guard_model(*_args, **_kwargs):
            return '{"answer":"test"}', {"total_tokens": 5}

        monkeypatch.setattr("server.app.automation.execution._invoke_model", guard_model)
        monkeypatch.setattr(worker_module, "execute_frozen_step", execute_frozen_step)
        await process_next()
        await process_next()
        guard_job = await jobs.get_job(guard_job.job_id, actor, is_admin=False)
        assert guard_job.status == "FAILED"
        assert len(guard_job.attempts) == 2
        guard_events = await jobs.list_events(guard_job.job_id, actor, is_admin=False)
        assert sum(event.event_type == "GUARDRAIL_RESULT" for event in guard_events) == 2
        async with pool.acquire() as conn:
            rows = await execute_sql(
                conn,
                "SELECT COUNT(*) FROM aio_guardrail_results WHERE job_id = :job_id",
                {"job_id": guard_job.job_id.bytes},
            )
        assert rows and rows[0][0] == 2

        interrupted = await jobs.rerun_job(cancelled.job_id, actor, roles)
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            _BLOCKED_WORKER,
            env={**os.environ, "AIO_AUTOMATION_WORKER_CONCURRENCY": "1"},
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            assert child.stdout is not None
            async with asyncio.timeout(30):
                while (line := await child.stdout.readline()).strip() != b"ATTEMPT_RUNNING":
                    assert line, "Worker exited before executing the job"
        finally:
            if child.returncode is None:
                child.kill()
            await child.wait()
        assert child.returncode == -9
        assert (await jobs.get_job(interrupted.job_id, actor, is_admin=False)).status == "RUNNING"

        async def recover(*_args):
            return ExecutionResult(output={"output": "recovered"}, text="recovered")

        monkeypatch.setattr(worker_module, "execute_frozen_step", recover)
        # Oracle releases a dead client's dequeue transaction asynchronously.
        await process_next(30)
        recovered = await jobs.get_job(interrupted.job_id, actor, is_admin=False)
        assert recovered.output == {"output": "recovered"}
        assert [item.status for item in recovered.attempts] == ["INTERRUPTED", "SUCCEEDED"]
        assert recovered.attempts[0].queue_message_id == recovered.attempts[1].queue_message_id
    finally:
        settings.model_configs = original_models
        service = get_agent_memory_service()
        scope = await service.resolve_job_scope(actor, DEFAULT_MEMORY_STORE_ID)
        async with service._operation(scope):
            await (await service._client(scope)).delete_user_async(scope.memory_user_id, cascade=True)
        await close_agent_memory()
        async with pool.acquire() as conn:
            await delete_user_memory_state(conn, actor)
            await execute_sql(
                conn, "DELETE FROM aio_schedules WHERE owner_user_id = :user_id", {"user_id": actor.bytes}
            )
            await execute_sql(
                conn,
                "DELETE FROM aio_jobs WHERE submitted_by_user_id = :user_id",
                binds={"user_id": actor.bytes},
                ignored_error_codes=frozenset(),
            )
            for definition_id in reversed(created_ids):
                await execute_sql(
                    conn,
                    "DELETE FROM aio_definitions WHERE definition_id = :definition_id",
                    binds={"definition_id": definition_id},
                    ignored_error_codes=frozenset(),
                )
            await execute_sql(
                conn,
                "DELETE FROM aio_users WHERE user_id = :user_id",
                binds={"user_id": actor.bytes},
                ignored_error_codes=frozenset(),
            )
            await conn.commit()
        await close_pool(pool)


_BLOCKED_WORKER = """
import asyncio
from server.app.automation import worker, worker_main

async def blocked(*args):
    print("ATTEMPT_RUNNING", flush=True)
    await asyncio.Event().wait()

async def skip_model_discovery():
    pass

worker.execute_frozen_step = blocked
worker_main._load_runtime_configuration = skip_model_discovery
worker_main.main()
"""


@pytest.mark.integration
@pytest.mark.db
async def test_txeq_exclusive_ownership_and_rollback_redelivery(async_oracle_connection):
    """Oracle, not an application lease, owns and redelivers one work message."""
    owner = async_oracle_connection
    envelope = QueueEnvelope(job_id=uuid4(), step_id=uuid4())
    await enqueue_work(owner, envelope)
    await owner.commit()

    contender = await oracledb.connect_async(
        user=TEST_DB_CONFIG["db_username"],
        password=TEST_DB_CONFIG["db_password"],
        dsn=TEST_DB_CONFIG["db_dsn"],
    )
    try:
        owned = await dequeue_queue(owner, oracledb.DEQ_NO_WAIT).deqone()
        assert owned is not None
        assert isinstance(owned.payload, bytes)
        assert decode_envelope(owned.payload) == envelope
        assert await dequeue_queue(contender, oracledb.DEQ_NO_WAIT).deqone() is None

        await owner.rollback()
        redelivered = await dequeue_queue(contender, oracledb.DEQ_NO_WAIT).deqone()
        assert redelivered is not None
        assert redelivered.msgid == owned.msgid
        assert redelivered.attempts == owned.attempts + 1
        await contender.commit()

        poison = QueueEnvelope(job_id=uuid4(), step_id=uuid4())
        await enqueue_work(owner, poison)
        await owner.commit()
        for expected_attempts in range(3):
            failed = await dequeue_queue(owner, oracledb.DEQ_NO_WAIT).deqone()
            assert failed is not None
            assert failed.attempts == expected_attempts
            await owner.rollback()
        assert await dequeue_queue(owner, oracledb.DEQ_NO_WAIT).deqone() is None
        exception_queue = cast(oracledb.AsyncQueue, contender.queue(EXCEPTION_QUEUE))
        exception_queue.deqoptions.wait = oracledb.DEQ_NO_WAIT
        exhausted = await exception_queue.deqone()
        assert exhausted is not None
        assert isinstance(exhausted.payload, bytes)
        assert decode_envelope(exhausted.payload) == poison
        await contender.commit()
    finally:
        await contender.close()
