"""Real Oracle Scheduler, TxEventQ, schedule ownership, and notification integration."""

import asyncio
import hashlib
from datetime import UTC, datetime
from uuid import UUID, uuid4

import oracledb
import pytest

from server.app.automation import jobs, notifications, repository, scheduler, schedules
from server.app.automation import worker as worker_module
from server.app.automation.execution import ExecutionResult, StepExecutionError
from server.app.automation.job_schemas import JobSubmit, QueueEnvelope
from server.app.automation.queue import decode_envelope, dequeue_queue, dequeue_schedule_queue
from server.app.automation.schemas import AgentDefinition, DefinitionCreate, ModelBinding
from server.app.automation.worker import AutomationWorker
from server.app.core.settings import settings
from server.app.database.config import close_pool
from server.app.database.migrations import run_schema_migrations
from server.app.database.registry import init_core_database
from server.app.database.sql import execute_sql
from server.app.models.schemas import ModelConfig
from server.tests.conftest import make_core_db_config


@pytest.mark.integration
@pytest.mark.db
async def test_scheduler_wakeup_concurrent_claim_and_notification(configure_db_env, monkeypatch):
    del configure_db_env
    config = make_core_db_config()
    pool = await init_core_database(config)
    for module in (jobs, notifications, repository, schedules, worker_module):
        monkeypatch.setattr(module, "require_core_pool", lambda: pool)
    monkeypatch.setattr(
        settings,
        "model_configs",
        [ModelConfig(type="ll", provider="openai", id="schedule-model", enabled=True, status="available")],
    )
    owner, outsider = uuid4(), uuid4()
    definition_id = None
    async with pool.acquire() as conn:
        for user in (owner, outsider):
            await execute_sql(
                conn,
                "INSERT INTO aio_users (user_id, username, auth_source, database_username, role, status) "
                "VALUES (:id, :name, 'DATABASE_END_USER', :name, 'MEMBER', 'ACTIVE')",
                {"id": user.bytes, "name": f"SCH_{user.hex[:20].upper()}"},
                ignored_error_codes=frozenset(),
            )
        await conn.commit()
    try:
        agent = await repository.create_definition(
            DefinitionCreate(
                name=f"Schedule agent {owner.hex[:8]}",
                spec=AgentDefinition(
                    kind="agent",
                    role="Worker",
                    instructions="Respond",
                    default_model=ModelBinding(provider="openai", id="schedule-model"),
                ),
            ),
            owner,
        )
        definition_id = agent.definition_id
        body = schedules.ScheduleInput(
            name="Every minute",
            target_definition_id=definition_id,
            target_revision=1,
            cron_expression="* * * * *",
            timezone="UTC",
            input={"prompt": "hello"},
            misfire_policy="run_once",
            notify_states=("SUCCEEDED",),
        )
        schedule = await schedules.save_schedule(body, owner, frozenset({"member"}))
        assert (await schedules.list_schedules(outsider, is_admin=False)) == []
        with pytest.raises(schedules.ScheduleNotFoundError):
            await schedules.get_schedule(schedule.schedule_id, outsider, is_admin=False)
        async with pool.acquire() as conn:
            await execute_sql(
                conn,
                "UPDATE aio_schedules SET next_run_at=SYSTIMESTAMP - INTERVAL '2' MINUTE WHERE schedule_id=:id",
                {"id": schedule.schedule_id.bytes},
                ignored_error_codes=frozenset(),
            )
            await conn.commit()
            async with conn.cursor() as cursor:
                await cursor.execute("BEGIN DBMS_SCHEDULER.RUN_JOB('AIO_SCHEDULE_TICK', TRUE); END;")
            message = await dequeue_schedule_queue(conn, oracledb.DEQ_NO_WAIT).deqone()
            assert message is not None and message.payload == b"tick"
            await conn.commit()

        barrier = asyncio.Event()
        claimed = asyncio.Event()

        async def first_consumer():
            async with pool.acquire() as conn:
                conn.autocommit = False
                count = await scheduler.process_due_schedules(conn)
                claimed.set()
                await barrier.wait()
                await conn.commit()
                return count

        async def second_consumer():
            await claimed.wait()
            async with pool.acquire() as conn:
                conn.autocommit = False
                count = await scheduler.process_due_schedules(conn)
                await conn.commit()
            barrier.set()
            return count

        async with asyncio.timeout(30):
            counts = await asyncio.gather(first_consumer(), second_consumer())
        assert sorted(counts) == [0, 1]
        async with pool.acquire() as conn:
            conn.autocommit = False
            fires = await execute_sql(
                conn, "SELECT job_id FROM aio_schedule_fires WHERE schedule_id=:id", {"id": schedule.schedule_id.bytes}
            )
            assert fires is not None and len(fires) == 1
            job_id = bytes(fires[0][0])
            await execute_sql(
                conn,
                "UPDATE aio_schedules SET notify_states=:states WHERE schedule_id=:id",
                {"id": schedule.schedule_id.bytes, "states": []},
                input_sizes={"states": oracledb.DB_TYPE_JSON},
            )
            await conn.commit()
            message = await dequeue_queue(conn, oracledb.DEQ_NO_WAIT).deqone()
            assert message is not None and isinstance(message.payload, bytes)
            envelope: QueueEnvelope = decode_envelope(message.payload)
            assert envelope.job_id.bytes == job_id
            monkeypatch.setattr(
                worker_module,
                "execute_frozen_step",
                lambda *_: asyncio.sleep(0, result=ExecutionResult(output={"output": "ok"}, text="ok")),
            )
            await AutomationWorker(concurrency=1).process_message(conn, envelope, bytes(message.msgid))
        notice = await notifications.list_notifications(owner)
        assert notice.unread_count == 1 and notice.items[0].job_id.bytes == job_id
        async with pool.acquire() as conn:
            # Replay the idempotent scheduling migration as an upgrade over existing data.
            await execute_sql(conn, "DELETE FROM aio_schema_migrations WHERE version=6")
            await conn.commit()
            await run_schema_migrations(conn)
            await conn.commit()
            attempts = await execute_sql(
                conn,
                "SELECT channel, status FROM aio_notification_delivery_attempts WHERE notification_id=:id",
                {"id": notice.items[0].notification_id.bytes},
            )
            assert attempts == [("in_app", "DELIVERED")]
        assert (await schedules.get_schedule(schedule.schedule_id, owner, is_admin=False)).target_revision == 1
        assert (await notifications.list_notifications(owner)).items[0].job_id.bytes == job_id
        assert (await jobs.get_job(UUID(bytes=job_id), owner, is_admin=False)).status == "SUCCEEDED"
        assert (await notifications.list_notifications(outsider)).items == ()
        with pytest.raises(notifications.NotificationNotFoundError):
            await notifications.mark_read(notice.items[0].notification_id, outsider)
        await notifications.mark_read(notice.items[0].notification_id, owner)
        assert (await notifications.list_notifications(owner)).unread_count == 0
        async with pool.acquire() as conn:
            conn.autocommit = False
            await execute_sql(
                conn,
                "UPDATE aio_schedules SET misfire_policy='skip', "
                "next_run_at=SYSTIMESTAMP - INTERVAL '5' MINUTE WHERE schedule_id=:id",
                {"id": schedule.schedule_id.bytes},
            )
            await conn.commit()
            assert await scheduler.process_due_schedules(conn) == 1
            await conn.commit()
            rows = await execute_sql(
                conn,
                "SELECT COUNT(*) FROM aio_schedule_fires WHERE schedule_id=:id",
                {"id": schedule.schedule_id.bytes},
            )
            assert rows is not None and rows[0][0] == 1
            await execute_sql(
                conn,
                "UPDATE aio_schedules SET misfire_policy='catch_up', catch_up_limit=3, "
                "next_run_at=SYSTIMESTAMP - INTERVAL '5' MINUTE WHERE schedule_id=:id",
                {"id": schedule.schedule_id.bytes},
            )
            await conn.commit()
            assert await scheduler.process_due_schedules(conn) == 1
            await conn.commit()
            rows = await execute_sql(
                conn,
                "SELECT COUNT(*) FROM aio_schedule_fires WHERE schedule_id=:id",
                {"id": schedule.schedule_id.bytes},
            )
            assert rows is not None and rows[0][0] == 4
            for _ in range(3):
                assert await dequeue_queue(conn, oracledb.DEQ_NO_WAIT).deqone() is not None
            await conn.commit()
            await execute_sql(
                conn,
                "UPDATE aio_schedules SET enabled=FALSE, next_run_at=SYSTIMESTAMP - INTERVAL '2' MINUTE "
                "WHERE schedule_id=:id",
                {"id": schedule.schedule_id.bytes},
            )
            await conn.commit()
            assert await scheduler.process_due_schedules(conn, now=datetime.now(UTC)) == 0
            await conn.rollback()
        direct = await jobs.submit_job(
            JobSubmit(target_definition_id=definition_id, input={"prompt": "direct"}, notify_states=("SUCCEEDED",)),
            owner,
            frozenset({"member"}),
        )
        async with pool.acquire() as conn:
            conn.autocommit = False
            message = await dequeue_queue(conn, oracledb.DEQ_NO_WAIT).deqone()
            assert message is not None and isinstance(message.payload, bytes)
            await AutomationWorker(concurrency=1).process_message(
                conn, decode_envelope(message.payload), bytes(message.msgid)
            )
        direct_notices = await notifications.list_notifications(owner)
        assert direct_notices.unread_count == 1 and any(item.job_id == direct.job_id for item in direct_notices.items)
        completed_direct = await jobs.get_job(direct.job_id, owner, is_admin=False)
        direct_artifacts = await jobs.list_artifacts(direct.job_id, owner, is_admin=False)
        assert direct_artifacts[0].attempt_id == completed_direct.attempts[0].attempt_id
        assert direct_artifacts[0].sha256 == hashlib.sha256(b"ok").hexdigest()
        cancelled = await jobs.submit_job(
            JobSubmit(target_definition_id=definition_id, input={"prompt": "cancel"}, notify_states=("CANCELLED",)),
            owner,
            frozenset({"member"}),
        )
        await jobs.cancel_job(cancelled.job_id, owner, is_admin=False)
        assert any(
            item.job_id == cancelled.job_id and item.event_type == "CANCELLED"
            for item in (await notifications.list_notifications(owner)).items
        )
        async with pool.acquire() as conn:
            conn.autocommit = False
            cancelled_message = await dequeue_queue(conn, oracledb.DEQ_NO_WAIT).deqone()
            assert cancelled_message is not None
            await conn.commit()

        async def fail(*_args):
            raise StepExecutionError("MODEL_ERROR", "Test failure")

        monkeypatch.setattr(worker_module, "execute_frozen_step", fail)
        failed = await jobs.submit_job(
            JobSubmit(target_definition_id=definition_id, input={"prompt": "fail"}, notify_states=("FAILED",)),
            owner,
            frozenset({"member"}),
        )
        async with pool.acquire() as conn:
            conn.autocommit = False
            message = await dequeue_queue(conn, oracledb.DEQ_NO_WAIT).deqone()
            assert message is not None and isinstance(message.payload, bytes)
            await AutomationWorker(concurrency=1).process_message(
                conn, decode_envelope(message.payload), bytes(message.msgid)
            )
        assert any(
            item.job_id == failed.job_id and item.event_type == "FAILED"
            for item in (await notifications.list_notifications(owner)).items
        )
        body = JobSubmit(target_definition_id=definition_id, input={"prompt": "deduplicate"})
        first, second = await asyncio.gather(
            jobs.submit_job(body, owner, frozenset({"member"}), idempotency_key="same-request"),
            jobs.submit_job(body, owner, frozenset({"member"}), idempotency_key="same-request"),
        )
        assert first.job_id == second.job_id
        from server.app.automation.idempotency import IdempotencyConflict  # noqa: PLC0415

        with pytest.raises(IdempotencyConflict):
            await jobs.submit_job(
                JobSubmit(target_definition_id=definition_id, input={"prompt": "different"}),
                owner,
                frozenset({"member"}),
                idempotency_key="same-request",
            )
        # A redelivered attempt with an undeclared tool must not invoke it twice.
        async with pool.acquire() as conn:
            conn.autocommit = False
            message = await dequeue_queue(conn, oracledb.DEQ_NO_WAIT).deqone()
            assert message is not None and isinstance(message.payload, bytes)
            envelope = decode_envelope(message.payload)
            assert envelope.job_id == first.job_id
            snapshot = dict(first.execution_snapshot)
            snapshot["tasks"] = {"agent": {"spec": {"tools": [{"name": "unsafe"}]}}}
            async with pool.acquire() as claim_conn:
                claim_conn.autocommit = False
                await execute_sql(
                    claim_conn,
                    "UPDATE aio_jobs SET execution_snapshot=:snapshot, status='RUNNING' WHERE job_id=:job",
                    {"snapshot": snapshot, "job": first.job_id.bytes},
                    input_sizes={"snapshot": oracledb.DB_TYPE_JSON},
                )
                await execute_sql(
                    claim_conn,
                    "UPDATE aio_job_steps SET status='RUNNING', attempt_count=1 WHERE step_id=:step",
                    {"step": envelope.step_id.bytes},
                )
                await execute_sql(
                    claim_conn,
                    "INSERT INTO aio_job_attempts (attempt_id,step_id,attempt_number,worker_id,"
                    "queue_message_id,status) "
                    "VALUES (SYS_GUID(),:step,1,'lost-worker',:message,'RUNNING')",
                    {"step": envelope.step_id.bytes, "message": bytes(message.msgid)},
                )
                other_step = uuid4()
                await execute_sql(
                    claim_conn,
                    "INSERT INTO aio_job_steps (step_id,job_id,node_name,definition_id,revision,status,input) "
                    "VALUES (:step,:job,'parallel',:definition,1,'QUEUED',:input)",
                    {"step": other_step.bytes, "job": first.job_id.bytes, "definition": definition_id, "input": {}},
                    input_sizes={"input": oracledb.DB_TYPE_JSON},
                )
                await claim_conn.commit()
            monkeypatch.setattr(settings, "automation_job_concurrency", 1)
            with pytest.raises(worker_module.JobCapacityExceeded):
                await AutomationWorker(concurrency=1)._claim(
                    QueueEnvelope(job_id=first.job_id, step_id=other_step), b"other"
                )
            await AutomationWorker(concurrency=1).process_message(conn, envelope, bytes(message.msgid))
        stopped = await jobs.get_job(first.job_id, owner, is_admin=False)
        assert stopped.status == "FAILED" and stopped.error is not None
        assert stopped.error["category"] == "UNSAFE_REDELIVERY"
        from server.app.automation.retention import prune_history  # noqa: PLC0415

        async with pool.acquire() as conn:
            conn.autocommit = False
            await execute_sql(
                conn,
                "UPDATE aio_job_events SET created=SYSTIMESTAMP - INTERVAL '40' DAY WHERE job_id=:id",
                {"id": direct.job_id.bytes},
            )
            await execute_sql(
                conn,
                "INSERT INTO aio_job_artifacts (artifact_id, job_id, name, media_type, content, size_bytes, created) "
                "VALUES (SYS_GUID(), :id, 'old.txt', 'text/plain', 'old', 3, SYSTIMESTAMP - INTERVAL '40' DAY)",
                {"id": direct.job_id.bytes},
            )
            await prune_history(conn, events_days=30, artifacts_days=30, jobs_days=0)
            await conn.commit()
            assert (
                await execute_sql(
                    conn, "SELECT event_id FROM aio_job_events WHERE job_id=:id", {"id": direct.job_id.bytes}
                )
                == []
            )
            assert (
                await execute_sql(
                    conn,
                    "SELECT artifact_id FROM aio_job_artifacts WHERE job_id=:id AND name='old.txt'",
                    {"id": direct.job_id.bytes},
                )
                == []
            )
        assert (await jobs.get_job(direct.job_id, owner, is_admin=False)).status == "SUCCEEDED"
        async with pool.acquire() as conn:
            conn.autocommit = False
            await execute_sql(
                conn,
                "UPDATE aio_jobs SET finished=SYSTIMESTAMP - INTERVAL '40' DAY WHERE job_id=:id",
                {"id": direct.job_id.bytes},
            )
            await prune_history(conn, events_days=0, artifacts_days=0, jobs_days=30)
            await conn.commit()
        with pytest.raises(jobs.JobNotFoundError):
            await jobs.get_job(direct.job_id, owner, is_admin=False)
    finally:
        async with pool.acquire() as conn:
            await execute_sql(conn, "DELETE FROM aio_schedules WHERE owner_user_id=:id", {"id": owner.bytes})
            await execute_sql(conn, "DELETE FROM aio_jobs WHERE submitted_by_user_id=:id", {"id": owner.bytes})
            if definition_id:
                await execute_sql(conn, "DELETE FROM aio_definitions WHERE definition_id=:id", {"id": definition_id})
            for user in (owner, outsider):
                await execute_sql(conn, "DELETE FROM aio_users WHERE user_id=:id", {"id": user.bytes})
            await conn.commit()
        await close_pool(pool)
