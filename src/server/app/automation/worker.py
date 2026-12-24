"""Durable TXEventQ automation worker."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import socket
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import oracledb
from jsonschema import Draft202012Validator

from server.app.automation import jobs
from server.app.automation.telemetry import operation, queue_delay
from server.app.core.settings import settings
from server.app.database.config import require_core_pool
from server.app.database.sql import execute_sql

from .execution import ExecutionResult, StepExecutionError, execute_frozen_step
from .job_schemas import QueueEnvelope
from .queue import decode_envelope, dequeue_queue, dequeue_schedule_queue, enqueue_work, verify_work_queue
from .schemas import PipelineDefinition, TaskDefinition

LOGGER = logging.getLogger(__name__)
_ARTIFACT_LIMIT_BYTES = 8 * 1024 * 1024


class JobCapacityExceeded(RuntimeError):
    """A pipeline already has its configured number of running steps."""


@dataclass(frozen=True)
class ClaimedStep:
    job_id: UUID
    step_id: UUID
    attempt_id: UUID
    attempt_number: int
    node_name: str
    step_input: dict[str, Any]
    snapshot: dict[str, Any]


class AutomationWorker:
    """Competing-consumer worker whose ownership is the open dequeue transaction."""

    def __init__(
        self,
        *,
        worker_id: str | None = None,
        concurrency: int | None = None,
        dequeue_wait_seconds: int | None = None,
        heartbeat_seconds: int | None = None,
    ) -> None:
        self.worker_id = worker_id or f"{socket.gethostname()}:{uuid4().hex[:12]}"
        self.concurrency = concurrency or settings.automation_worker_concurrency
        self.dequeue_wait_seconds = dequeue_wait_seconds or settings.automation_dequeue_wait_seconds
        self.heartbeat_seconds = heartbeat_seconds or settings.automation_worker_heartbeat_seconds
        self._active: set[UUID] = set()
        self._stop = asyncio.Event()

    async def run(self) -> None:
        pool = require_core_pool()
        if settings.db_pool_size < self.concurrency + 4:
            raise RuntimeError(
                "AIO_DB_POOL_SIZE must be at least automation worker concurrency + 4 "
                "for dequeue ownership, cancellation checks, and heartbeat"
            )
        async with pool.acquire() as conn:
            await verify_work_queue(conn)
        await self._heartbeat("STARTING")
        heartbeat = asyncio.create_task(self._heartbeat_loop(), name=f"automation-heartbeat:{self.worker_id}")
        consumers = [
            asyncio.create_task(self._consumer(index), name=f"automation-consumer:{self.worker_id}:{index}")
            for index in range(self.concurrency)
        ]
        consumers.append(
            asyncio.create_task(
                self._consumer(self.concurrency, evaluation=True),
                name=f"automation-evaluations:{self.worker_id}",
            )
        )
        consumers.append(asyncio.create_task(self._schedule_consumer(), name=f"automation-schedules:{self.worker_id}"))
        stop = asyncio.create_task(self._stop.wait())
        tasks = [stop, heartbeat, *consumers]
        tasks.append(asyncio.create_task(self._retention_loop(), name=f"automation-retention:{self.worker_id}"))
        if settings.automation_local_runner_enabled or settings.automation_kubernetes_runner_enabled:
            tasks.append(asyncio.create_task(self._sandbox_cleanup_loop(), name=f"sandbox-cleanup:{self.worker_id}"))
        try:
            await self._heartbeat("READY")
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done - {stop}:
                task.result()
                raise RuntimeError(f"{task.get_name()} exited unexpectedly")
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self._heartbeat("STOPPING")

    def stop(self) -> None:
        self._stop.set()

    async def _heartbeat(self, status: str) -> None:
        pool = require_core_pool()
        async with pool.acquire() as conn:
            await execute_sql(
                conn,
                """
                MERGE INTO aio_worker_heartbeats target
                USING (SELECT :worker_id worker_id FROM DUAL) source
                   ON (target.worker_id = source.worker_id)
                WHEN MATCHED THEN UPDATE SET
                    status = :status, concurrency = :concurrency,
                    active_tasks = :active_tasks, updated = SYSTIMESTAMP
                WHEN NOT MATCHED THEN INSERT
                    (worker_id, status, concurrency, active_tasks)
                    VALUES (:worker_id, :status, :concurrency, :active_tasks)
                """,
                binds={
                    "worker_id": self.worker_id,
                    "status": status,
                    "concurrency": self.concurrency,
                    "active_tasks": len(self._active),
                },
                ignored_error_codes=frozenset(),
            )
            await conn.commit()

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(self.heartbeat_seconds)
            await self._heartbeat("READY")

    async def _sandbox_cleanup_loop(self) -> None:
        from .runners.kubernetes import KubernetesRunner  # noqa: PLC0415
        from .runners.local import PodmanRunner  # noqa: PLC0415
        from .schemas import ExecutionLimits  # noqa: PLC0415

        runners = []
        if settings.automation_local_runner_enabled:
            runners.append(PodmanRunner(ExecutionLimits()))
        if settings.automation_kubernetes_runner_enabled and settings.automation_kubernetes_network_enforced:
            for namespace in (
                settings.automation_kubernetes_isolated_namespace,
                settings.automation_kubernetes_restricted_namespace,
            ):
                if namespace:
                    runners.append(
                        KubernetesRunner(
                            ExecutionLimits(),
                            namespace,
                            settings.automation_kubernetes_pod_pids_limit,
                            settings.automation_kubernetes_node_label,
                        )
                    )
        while True:
            for runner in runners:
                try:
                    async with require_core_pool().acquire() as conn:
                        await runner.reconcile(conn)
                except Exception as exc:
                    LOGGER.warning("Sandbox resource reconciliation failed category=%s", type(exc).__name__)
            await asyncio.sleep(60)

    async def _retention_loop(self) -> None:
        from .retention import prune_history  # noqa: PLC0415

        while True:
            try:
                async with require_core_pool().acquire() as conn:
                    previous_autocommit = conn.autocommit
                    conn.autocommit = False
                    try:
                        await prune_history(
                            conn,
                            events_days=settings.automation_event_retention_days,
                            artifacts_days=settings.automation_artifact_retention_days,
                            jobs_days=settings.automation_job_retention_days,
                        )
                        await conn.commit()
                    except BaseException:
                        await conn.rollback()
                        raise
                    finally:
                        conn.autocommit = previous_autocommit
            except Exception as exc:
                LOGGER.warning("Automation retention failed category=%s", type(exc).__name__)
            await asyncio.sleep(3600)

    async def _schedule_consumer(self) -> None:
        from .scheduler import process_due_schedules  # noqa: PLC0415

        pool = require_core_pool()
        while True:
            async with pool.acquire() as conn:
                previous_autocommit = conn.autocommit
                conn.autocommit = False
                try:
                    message = await dequeue_schedule_queue(conn, self.dequeue_wait_seconds).deqone()
                    if message is None:
                        await conn.rollback()
                        continue
                    if message.payload != b"tick":
                        LOGGER.warning("Discarding an invalid schedule wakeup")
                        await conn.commit()
                        continue
                    await process_due_schedules(conn)
                    await conn.commit()
                except asyncio.CancelledError:
                    await conn.rollback()
                    raise
                except Exception as exc:
                    await conn.rollback()
                    LOGGER.warning("Schedule wakeup processing failed category=%s", type(exc).__name__)
                    await asyncio.sleep(1)
                finally:
                    conn.autocommit = previous_autocommit

    async def _consumer(self, _index: int, *, evaluation: bool = False) -> None:
        pool = require_core_pool()
        while True:
            async with pool.acquire() as conn:
                previous_autocommit = conn.autocommit
                conn.autocommit = False
                try:
                    message = await dequeue_queue(conn, self.dequeue_wait_seconds, evaluation=evaluation).deqone()
                    if message is None:
                        await conn.rollback()
                        continue
                    try:
                        payload = message.payload
                        if not isinstance(payload, (bytes, str)):
                            raise ValueError("Automation work message is not a RAW payload")
                        envelope = decode_envelope(payload)
                        if (envelope.evaluation_id is not None) != evaluation:
                            raise ValueError("Message was sent to the wrong automation queue")
                    except Exception as exc:
                        LOGGER.warning(
                            "Discarding an invalid automation queue envelope category=%s", type(exc).__name__
                        )
                        await conn.commit()
                        continue
                    await self.process_message(conn, envelope, bytes(message.msgid))
                except asyncio.CancelledError:
                    await conn.rollback()
                    raise
                except Exception as exc:
                    LOGGER.warning("Automation work rolled back for redelivery category=%s", type(exc).__name__)
                    await conn.rollback()
                finally:
                    conn.autocommit = previous_autocommit

    @operation("attempt.process")
    async def process_message(
        self,
        dequeue_conn: oracledb.AsyncConnection,
        envelope: QueueEnvelope,
        message_id: bytes,
    ) -> None:
        if envelope.evaluation_id is not None:
            await self._process_evaluation(dequeue_conn, envelope)
            return
        try:
            claimed = await self._claim(envelope, message_id)
        except JobCapacityExceeded:
            await enqueue_work(dequeue_conn, envelope, delay_seconds=1)
            await dequeue_conn.commit()
            return
        if claimed is None:
            await dequeue_conn.commit()
            return
        self._active.add(claimed.step_id)
        from .runners.base import deferred_cleanup  # noqa: PLC0415

        pending = []
        cleanup_token = deferred_cleanup.set(pending)
        try:
            result, failure = await self._execute_with_cancellation(claimed)
            await self._publish_with_retry(dequeue_conn, claimed, result=result, failure=failure)
            for runner, handle in pending:
                try:
                    await runner.cleanup(handle)
                except Exception as exc:
                    LOGGER.warning("Sandbox cleanup failed category=%s", type(exc).__name__)
        finally:
            deferred_cleanup.reset(cleanup_token)
            self._active.discard(claimed.step_id)

    async def _publish_with_retry(
        self,
        conn: oracledb.AsyncConnection,
        claimed: ClaimedStep,
        *,
        result: ExecutionResult | None,
        failure: StepExecutionError | None,
    ) -> None:
        """Retry transient publication errors only while the dequeue transaction is intact."""
        await execute_sql(conn, "SAVEPOINT aio_before_publication", ignored_error_codes=frozenset())
        for attempt in range(3):
            try:
                await self._finish(conn, claimed, result=result, failure=failure)
                return
            except oracledb.OperationalError:
                if attempt == 2:
                    raise
                # This fails closed if the session or transaction was lost, including an uncertain commit.
                await execute_sql(conn, "ROLLBACK TO SAVEPOINT aio_before_publication", ignored_error_codes=frozenset())
                await asyncio.sleep(0.1 * (2**attempt))

    async def _claim(self, envelope: QueueEnvelope, message_id: bytes) -> ClaimedStep | None:  # noqa: PLR0911, PLR0915
        pool = require_core_pool()
        async with pool.acquire() as conn:
            previous_autocommit = conn.autocommit
            conn.autocommit = False
            try:
                rows = await execute_sql(
                    conn,
                    """
                    SELECT j.status, j.cancel_requested, JSON_SERIALIZE(j.execution_snapshot RETURNING CLOB),
                           u.status, u.role, s.status, s.node_name,
                           JSON_SERIALIZE(s.input RETURNING CLOB), s.attempt_count,
                           (CAST(SYS_EXTRACT_UTC(SYSTIMESTAMP) AS DATE) -
                            CAST(SYS_EXTRACT_UTC(s.queued) AS DATE)) * 86400
                      FROM aio_jobs j
                      JOIN aio_job_steps s ON s.job_id = j.job_id
                      JOIN aio_users u ON u.user_id = j.submitted_by_user_id
                     WHERE j.job_id = :job_id AND s.step_id = :step_id
                     FOR UPDATE OF j.status
                    """,
                    binds={"job_id": envelope.job_id.bytes, "step_id": envelope.step_id.bytes},
                    max_rows=1,
                )
                if not rows:
                    await conn.rollback()
                    return None
                (
                    job_status,
                    cancel_requested,
                    snapshot,
                    user_status,
                    user_role,
                    step_status,
                    node_name,
                    step_input,
                    count,
                    delay_seconds,
                ) = rows[0]
                if cancel_requested or job_status in {"CANCELLED", "FAILED", "SUCCEEDED"}:
                    if step_status not in {"SUCCEEDED", "FAILED", "CANCELLED"}:
                        await execute_sql(
                            conn,
                            "UPDATE aio_job_steps SET status = 'CANCELLED', finished = SYSTIMESTAMP "
                            "WHERE step_id = :step_id",
                            binds={"step_id": envelope.step_id.bytes},
                            ignored_error_codes=frozenset(),
                        )
                        await execute_sql(
                            conn,
                            "UPDATE aio_job_attempts SET status = 'INTERRUPTED', finished = SYSTIMESTAMP "
                            "WHERE step_id = :step_id AND status = 'RUNNING'",
                            binds={"step_id": envelope.step_id.bytes},
                        )
                        if job_status == "CANCEL_REQUESTED":
                            await self._finalize_cancelled_job(conn, envelope.job_id)
                        await conn.commit()
                    else:
                        await conn.rollback()
                    return None
                if step_status in {"SUCCEEDED", "FAILED", "CANCELLED"}:
                    await conn.rollback()
                    return None
                if step_status != "RUNNING":
                    active = await execute_sql(
                        conn,
                        "SELECT COUNT(*) FROM aio_job_steps WHERE job_id=:job AND status='RUNNING'",
                        {"job": envelope.job_id.bytes},
                        max_rows=1,
                    )
                    if active and int(active[0][0]) >= settings.automation_job_concurrency:
                        await conn.rollback()
                        raise JobCapacityExceeded()
                if step_status == "RUNNING":
                    running = await execute_sql(
                        conn,
                        "SELECT queue_message_id FROM aio_job_attempts WHERE step_id = :step_id AND status = 'RUNNING'",
                        binds={"step_id": envelope.step_id.bytes},
                    )
                    if running and running[0][0] != message_id:
                        await conn.rollback()
                        return None
                    saved = json.loads(snapshot) if isinstance(snapshot, str) else snapshot
                    task = saved.get("tasks", {}).get(node_name, {}).get("spec", {})
                    if any(tool.get("retry_safety") != "idempotent" for tool in task.get("tools", [])) or (
                        task.get("execution_profile") and task.get("sandbox_retry_safety") != "idempotent"
                    ):
                        error = {
                            "category": "UNSAFE_REDELIVERY",
                            "message": "The previous attempt may have invoked a tool that is not safe to retry",
                        }
                        await execute_sql(
                            conn,
                            "UPDATE aio_job_attempts SET status='INTERRUPTED', finished=SYSTIMESTAMP "
                            "WHERE step_id=:step AND status='RUNNING'",
                            {"step": envelope.step_id.bytes},
                        )
                        await execute_sql(
                            conn,
                            "UPDATE aio_job_steps SET status='FAILED', error=:error, finished=SYSTIMESTAMP "
                            "WHERE step_id=:step",
                            {"step": envelope.step_id.bytes, "error": error},
                            input_sizes={"error": oracledb.DB_TYPE_JSON},
                        )
                        await execute_sql(
                            conn,
                            "UPDATE aio_job_steps SET status='CANCELLED', finished=SYSTIMESTAMP "
                            "WHERE job_id=:job AND step_id<>:step AND status IN ('WAITING','QUEUED')",
                            {"job": envelope.job_id.bytes, "step": envelope.step_id.bytes},
                        )
                        await execute_sql(
                            conn,
                            "UPDATE aio_jobs SET status='FAILED', error=:error, finished=SYSTIMESTAMP "
                            "WHERE job_id=:job",
                            {"job": envelope.job_id.bytes, "error": error},
                            input_sizes={"error": oracledb.DB_TYPE_JSON},
                        )
                        await jobs.record_event(
                            conn, envelope.job_id, "UNSAFE_REDELIVERY", error, step_id=envelope.step_id
                        )
                        await conn.commit()
                        return None

                if user_status != "ACTIVE" or user_role not in {"ADMIN", "MEMBER"}:
                    await execute_sql(
                        conn,
                        "UPDATE aio_jobs SET status = 'FAILED', error = :error, finished = SYSTIMESTAMP "
                        "WHERE job_id = :job_id",
                        binds={
                            "job_id": envelope.job_id.bytes,
                            "error": {"category": "AUTHORIZATION", "message": "Submitting user is not active"},
                        },
                        input_sizes={"error": oracledb.DB_TYPE_JSON},
                        ignored_error_codes=frozenset(),
                    )
                    await execute_sql(
                        conn,
                        "UPDATE aio_job_steps SET status = 'CANCELLED', finished = SYSTIMESTAMP "
                        "WHERE job_id = :job_id AND status IN ('WAITING', 'QUEUED') AND step_id <> :step_id",
                        binds={"job_id": envelope.job_id.bytes, "step_id": envelope.step_id.bytes},
                    )
                    await execute_sql(
                        conn,
                        "UPDATE aio_job_attempts SET status = 'INTERRUPTED', finished = SYSTIMESTAMP "
                        "WHERE step_id = :step_id AND status = 'RUNNING'",
                        binds={"step_id": envelope.step_id.bytes},
                    )
                    await execute_sql(
                        conn,
                        "UPDATE aio_job_steps SET status = 'FAILED', error = :error, finished = SYSTIMESTAMP "
                        "WHERE step_id = :step_id",
                        binds={
                            "step_id": envelope.step_id.bytes,
                            "error": {"category": "AUTHORIZATION", "message": "Submitting user is not active"},
                        },
                        input_sizes={"error": oracledb.DB_TYPE_JSON},
                        ignored_error_codes=frozenset(),
                    )
                    await conn.commit()
                    return None

                attempt_number = int(count) + 1
                if delay_seconds is not None:
                    queue_delay(float(delay_seconds))
                attempt_id = uuid4()
                await execute_sql(
                    conn,
                    """
                    UPDATE aio_job_attempts
                       SET status = 'INTERRUPTED', finished = SYSTIMESTAMP,
                           error = JSON_OBJECT('category' VALUE 'REDELIVERED',
                                               'message' VALUE 'Queue ownership was lost before completion')
                     WHERE step_id = :step_id AND status = 'RUNNING'
                    """,
                    binds={"step_id": envelope.step_id.bytes},
                    ignored_error_codes=frozenset(),
                )
                await execute_sql(
                    conn,
                    """
                    INSERT INTO aio_job_attempts
                        (attempt_id, step_id, attempt_number, worker_id, queue_message_id, status)
                    VALUES
                        (:attempt_id, :step_id, :attempt_number, :worker_id, :message_id, 'RUNNING')
                    """,
                    binds={
                        "attempt_id": attempt_id.bytes,
                        "step_id": envelope.step_id.bytes,
                        "attempt_number": attempt_number,
                        "worker_id": self.worker_id,
                        "message_id": message_id,
                    },
                    ignored_error_codes=frozenset(),
                )
                await execute_sql(
                    conn,
                    """
                    UPDATE aio_job_steps
                       SET status = 'RUNNING', attempt_count = :attempt_number,
                           started = COALESCE(started, SYSTIMESTAMP), error = NULL
                     WHERE step_id = :step_id
                    """,
                    binds={"step_id": envelope.step_id.bytes, "attempt_number": attempt_number},
                    ignored_error_codes=frozenset(),
                )
                await execute_sql(
                    conn,
                    """
                    UPDATE aio_jobs
                       SET status = 'RUNNING', started = COALESCE(started, SYSTIMESTAMP)
                     WHERE job_id = :job_id
                    """,
                    binds={"job_id": envelope.job_id.bytes},
                    ignored_error_codes=frozenset(),
                )
                await jobs.record_event(
                    conn,
                    envelope.job_id,
                    "STEP_STARTED",
                    {"node_name": node_name, "attempt": attempt_number, "worker_id": self.worker_id},
                    step_id=envelope.step_id,
                )
                await conn.commit()
                return ClaimedStep(
                    job_id=envelope.job_id,
                    step_id=envelope.step_id,
                    attempt_id=attempt_id,
                    attempt_number=attempt_number,
                    node_name=node_name,
                    step_input=json.loads(step_input),
                    snapshot=json.loads(snapshot),
                )
            except BaseException:
                await conn.rollback()
                raise
            finally:
                conn.autocommit = previous_autocommit

    async def _execute_with_cancellation(
        self,
        claimed: ClaimedStep,
    ) -> tuple[ExecutionResult | None, StepExecutionError | None]:
        timeout = self._timeout_seconds(claimed)
        from .retrieval import retrieval_sink  # noqa: PLC0415
        from .runners.base import ExecutionIdentity, execution_identity, log_sink  # noqa: PLC0415

        async def stream_sandbox_log(run_id: UUID, content: str) -> None:
            async with require_core_pool().acquire() as conn:
                await jobs.record_event(
                    conn,
                    claimed.job_id,
                    "SANDBOX_LOG",
                    {"attempt": claimed.attempt_number, "run_id": str(run_id), "content": content},
                    step_id=claimed.step_id,
                )
                await conn.commit()

        async def record_retrieval(binding) -> None:
            async with require_core_pool().acquire() as conn:
                await jobs.record_event(
                    conn,
                    claimed.job_id,
                    "VECTOR_STORE_QUERIED",
                    {
                        "database_alias": binding.database_alias,
                        "vector_store": binding.vector_store,
                        "attempt": claimed.attempt_number,
                    },
                    step_id=claimed.step_id,
                )
                await conn.commit()

        token = execution_identity.set(ExecutionIdentity(claimed.job_id, claimed.step_id, claimed.attempt_id))
        log_token = log_sink.set(stream_sandbox_log)
        retrieval_token = retrieval_sink.set(record_retrieval)
        try:
            execution = asyncio.create_task(
                execute_frozen_step(claimed.snapshot, claimed.node_name, claimed.step_input),
                name=f"automation-execution:{claimed.step_id}",
            )
        finally:
            retrieval_sink.reset(retrieval_token)
            log_sink.reset(log_token)
            execution_identity.reset(token)
        try:
            async with asyncio.timeout(timeout):
                while True:
                    done, _pending = await asyncio.wait({execution}, timeout=1)
                    if done:
                        return execution.result(), None
                    if await self._cancel_requested(claimed.job_id):
                        return None, StepExecutionError("CANCELLED", "Job cancellation was requested")
        except TimeoutError:
            return None, StepExecutionError("TIMEOUT", f"Task exceeded its {timeout}-second timeout")
        except StepExecutionError as exc:
            return None, exc
        finally:
            if not execution.done():
                execution.cancel()
                await asyncio.gather(execution, return_exceptions=True)

    def _timeout_seconds(self, claimed: ClaimedStep) -> int:
        if claimed.snapshot["target"]["kind"] == "agent":
            return settings.automation_agent_timeout_seconds
        task = TaskDefinition.model_validate(claimed.snapshot["tasks"][claimed.node_name]["spec"])
        return task.timeout_seconds

    async def _cancel_requested(self, job_id: UUID) -> bool:
        pool = require_core_pool()
        async with pool.acquire() as conn:
            rows = await execute_sql(
                conn,
                "SELECT cancel_requested FROM aio_jobs WHERE job_id = :job_id",
                binds={"job_id": job_id.bytes},
                max_rows=1,
            )
        return not rows or bool(rows[0][0])

    async def _finish(
        self,
        conn: oracledb.AsyncConnection,
        claimed: ClaimedStep,
        *,
        result: ExecutionResult | None,
        failure: StepExecutionError | None,
    ) -> None:
        rows = await execute_sql(
            conn,
            """
            SELECT j.cancel_requested, j.status, u.status, u.role
              FROM aio_jobs j
              JOIN aio_users u ON u.user_id = j.submitted_by_user_id
             WHERE j.job_id = :job_id
             FOR UPDATE
            """,
            binds={"job_id": claimed.job_id.bytes},
            max_rows=1,
        )
        if not rows:
            await conn.commit()
            return
        cancel_requested, job_status, user_status, user_role = rows[0]
        if cancel_requested or (failure and failure.category == "CANCELLED"):
            await self._finish_cancelled(conn, claimed)
        elif job_status in {"FAILED", "CANCELLED", "SUCCEEDED"}:
            await self._finish_attempt(conn, claimed, "CANCELLED")
            await execute_sql(
                conn,
                "UPDATE aio_job_steps SET status = 'CANCELLED', finished = SYSTIMESTAMP "
                "WHERE step_id = :step_id AND status = 'RUNNING'",
                binds={"step_id": claimed.step_id.bytes},
            )
            await conn.commit()
        elif str(user_status).upper() != "ACTIVE" or str(user_role).upper() not in {"ADMIN", "MEMBER"}:
            await self._finish_failure(
                conn,
                claimed,
                StepExecutionError("AUTHORIZATION", "Submitting user is no longer permitted to run jobs"),
            )
        elif failure is not None:
            await self._record_guardrails(conn, claimed, failure.guardrails)
            await self._finish_failure(conn, claimed, failure)
        elif result is not None:
            await self._record_guardrails(conn, claimed, result.guardrails)
            if claimed.snapshot["target"]["kind"] != "agent":
                task = TaskDefinition.model_validate(claimed.snapshot["tasks"][claimed.node_name]["spec"])
                if task.agent_memory and claimed.snapshot.get("use_agent_memory", True):
                    from .memory import append_result  # noqa: PLC0415

                    try:
                        await append_result(
                            UUID(claimed.snapshot["submitted_by"]["user_id"]),
                            claimed.step_id,
                            task.agent_memory,
                            claimed.step_input,
                            result.output,
                        )
                    except Exception:
                        await self._finish_failure(
                            conn,
                            claimed,
                            StepExecutionError("RESOURCE_UNAVAILABLE", "Agent Memory persistence failed"),
                        )
                        return
            await self._finish_success(conn, claimed, result)
        else:  # pragma: no cover - defensive invariant
            raise RuntimeError("Automation execution produced neither a result nor a failure")

    async def _record_guardrails(self, conn, claimed: ClaimedStep, checks: tuple[dict, ...]) -> None:
        for check in checks:
            await execute_sql(
                conn,
                """
                INSERT INTO aio_guardrail_results
                    (result_id, job_id, step_id, guardrail_definition_id, guardrail_revision, placement, status, report)
                VALUES (:result_id, :job_id, :step_id, :definition_id, :revision, :placement, :status, :report)
                """,
                binds={
                    "result_id": uuid4().bytes,
                    "job_id": claimed.job_id.bytes,
                    "step_id": claimed.step_id.bytes,
                    "definition_id": check["definition_id"],
                    "revision": check["revision"],
                    "placement": check["placement"].upper(),
                    "status": check.get("status", "PASSED" if check["passed"] else "FAILED"),
                    "report": {
                        "message": check["message"],
                        "attempt": claimed.attempt_number,
                        "score": check.get("score"),
                        "usage": check.get("usage"),
                        "duration_ms": check.get("duration_ms"),
                    },
                },
                input_sizes={"report": oracledb.DB_TYPE_JSON},
                ignored_error_codes=frozenset(),
            )
            await jobs.record_event(
                conn,
                claimed.job_id,
                "GUARDRAIL_RESULT",
                {
                    "definition_id": check["definition_id"],
                    "revision": check["revision"],
                    "placement": check["placement"],
                    "passed": check["passed"],
                    "message": check["message"],
                    "attempt": claimed.attempt_number,
                    "status": check.get("status", "PASSED" if check["passed"] else "FAILED"),
                    "score": check.get("score"),
                    "usage": check.get("usage"),
                    "duration_ms": check.get("duration_ms"),
                },
                step_id=claimed.step_id,
            )

    async def _finish_cancelled(self, conn: oracledb.AsyncConnection, claimed: ClaimedStep) -> None:
        error = {"category": "CANCELLED", "message": "Job cancellation was requested"}
        await self._finish_attempt(conn, claimed, "CANCELLED", error=error)
        await execute_sql(
            conn,
            "UPDATE aio_job_steps SET status = 'CANCELLED', error = :error, finished = SYSTIMESTAMP "
            "WHERE step_id = :step_id AND status <> 'SUCCEEDED'",
            binds={"step_id": claimed.step_id.bytes, "error": error},
            input_sizes={"error": oracledb.DB_TYPE_JSON},
            ignored_error_codes=frozenset(),
        )
        await execute_sql(
            conn,
            "UPDATE aio_job_steps SET status = 'CANCELLED', finished = SYSTIMESTAMP "
            "WHERE job_id = :job_id AND status IN ('WAITING', 'QUEUED')",
            binds={"job_id": claimed.job_id.bytes},
            ignored_error_codes=frozenset(),
        )
        await self._finalize_cancelled_job(conn, claimed.job_id)
        await conn.commit()

    async def _finalize_cancelled_job(self, conn: oracledb.AsyncConnection, job_id: UUID) -> None:
        rows = await execute_sql(
            conn,
            "SELECT 1 FROM aio_job_steps WHERE job_id = :job_id AND status = 'RUNNING' FETCH FIRST 1 ROW ONLY",
            binds={"job_id": job_id.bytes},
        )
        if not rows:
            await execute_sql(
                conn,
                "UPDATE aio_jobs SET status = 'CANCELLED', finished = SYSTIMESTAMP WHERE job_id = :job_id",
                binds={"job_id": job_id.bytes},
            )
            await jobs.record_event(conn, job_id, "JOB_CANCELLED", {})

    async def _finish_attempt(
        self,
        conn: oracledb.AsyncConnection,
        claimed: ClaimedStep,
        status: str,
        *,
        usage: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
    ) -> None:
        await execute_sql(
            conn,
            """
            UPDATE aio_job_attempts
               SET status = :status, usage = :usage, error = :error, finished = SYSTIMESTAMP
             WHERE attempt_id = :attempt_id AND status = 'RUNNING'
            """,
            binds={
                "status": status,
                "usage": usage,
                "error": error,
                "attempt_id": claimed.attempt_id.bytes,
            },
            input_sizes={"usage": oracledb.DB_TYPE_JSON, "error": oracledb.DB_TYPE_JSON},
            ignored_error_codes=frozenset(),
        )

    def _retry_policy(self, claimed: ClaimedStep):
        if claimed.snapshot["target"]["kind"] == "agent":
            return None
        return TaskDefinition.model_validate(claimed.snapshot["tasks"][claimed.node_name]["spec"]).retry

    async def _record_sandbox_logs(self, conn, claimed: ClaimedStep, logs: str | None) -> None:
        if not logs:
            return
        content = logs.encode("utf-8")[:_ARTIFACT_LIMIT_BYTES].decode("utf-8", errors="ignore")
        await execute_sql(
            conn,
            "INSERT INTO aio_job_artifacts (artifact_id, job_id, step_id, name, media_type, content, size_bytes, "
            "attempt_id, sha256) VALUES (:artifact_id, :job_id, :step_id, :name, 'text/plain; charset=utf-8', "
            ":content, :size_bytes, :attempt_id, :sha256)",
            binds={
                "artifact_id": uuid4().bytes,
                "job_id": claimed.job_id.bytes,
                "step_id": claimed.step_id.bytes,
                "name": f"{claimed.node_name}-attempt-{claimed.attempt_number}.log",
                "content": content,
                "size_bytes": len(content.encode("utf-8")),
                "attempt_id": claimed.attempt_id.bytes,
                "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            },
            input_sizes={"content": oracledb.DB_TYPE_CLOB},
            ignored_error_codes=frozenset(),
        )

    async def _finish_failure(
        self,
        conn: oracledb.AsyncConnection,
        claimed: ClaimedStep,
        failure: StepExecutionError,
    ) -> None:
        error = {"category": failure.category, "message": str(failure)}
        policy = self._retry_policy(claimed)
        retry = bool(
            failure.category != "AUTHORIZATION"
            and policy
            and claimed.attempt_number <= policy.max_retries
            and failure.category in policy.retryable_categories
        )
        task_data = claimed.snapshot.get("tasks", {}).get(claimed.node_name, {}).get("spec", {})
        if any(tool.get("retry_safety") != "idempotent" for tool in task_data.get("tools", [])):
            retry = False
        if task_data.get("execution_profile") and task_data.get("sandbox_retry_safety") != "idempotent":
            retry = False
        await self._finish_attempt(conn, claimed, "FAILED", error=error)
        await self._record_sandbox_logs(conn, claimed, failure.logs)
        if retry and policy is not None:
            delay = min(
                policy.max_backoff_seconds,
                policy.initial_backoff_seconds * (2 ** (claimed.attempt_number - 1)),
            )
            await execute_sql(
                conn,
                "UPDATE aio_job_steps SET status = 'QUEUED', error = :error, queued = SYSTIMESTAMP "
                "WHERE step_id = :step_id",
                binds={"step_id": claimed.step_id.bytes, "error": error},
                input_sizes={"error": oracledb.DB_TYPE_JSON},
                ignored_error_codes=frozenset(),
            )
            await enqueue_work(
                conn,
                QueueEnvelope(job_id=claimed.job_id, step_id=claimed.step_id),
                delay_seconds=delay,
            )
            await jobs.record_event(
                conn,
                claimed.job_id,
                "STEP_RETRY_SCHEDULED",
                {"attempt": claimed.attempt_number, "delay_seconds": delay, **error},
                step_id=claimed.step_id,
            )
            await conn.commit()
            return

        await execute_sql(
            conn,
            "UPDATE aio_job_steps SET status = 'FAILED', error = :error, finished = SYSTIMESTAMP "
            "WHERE step_id = :step_id",
            binds={"step_id": claimed.step_id.bytes, "error": error},
            input_sizes={"error": oracledb.DB_TYPE_JSON},
            ignored_error_codes=frozenset(),
        )
        await execute_sql(
            conn,
            "UPDATE aio_job_steps SET status = 'CANCELLED', finished = SYSTIMESTAMP "
            "WHERE job_id = :job_id AND status IN ('WAITING', 'QUEUED')",
            binds={"job_id": claimed.job_id.bytes},
            ignored_error_codes=frozenset(),
        )
        await execute_sql(
            conn,
            "UPDATE aio_jobs SET status = 'FAILED', error = :error, finished = SYSTIMESTAMP WHERE job_id = :job_id",
            binds={"job_id": claimed.job_id.bytes, "error": error},
            input_sizes={"error": oracledb.DB_TYPE_JSON},
            ignored_error_codes=frozenset(),
        )
        await jobs.record_event(conn, claimed.job_id, "STEP_FAILED", error, step_id=claimed.step_id)
        await conn.commit()

    async def _finish_success(
        self,
        conn: oracledb.AsyncConnection,
        claimed: ClaimedStep,
        result: ExecutionResult,
    ) -> None:
        is_pipeline = claimed.snapshot["target"]["kind"] == "pipeline"
        if is_pipeline:
            await execute_sql(conn, "SAVEPOINT aio_before_pipeline_publication", ignored_error_codes=frozenset())
        await self._finish_attempt(conn, claimed, "SUCCEEDED", usage=result.usage)
        await execute_sql(
            conn,
            "UPDATE aio_job_steps SET status = 'SUCCEEDED', output = :output, error = NULL, "
            "finished = SYSTIMESTAMP WHERE step_id = :step_id",
            binds={"step_id": claimed.step_id.bytes, "output": result.output},
            input_sizes={"output": oracledb.DB_TYPE_JSON},
            ignored_error_codes=frozenset(),
        )
        content = result.text.encode("utf-8")
        if len(content) <= _ARTIFACT_LIMIT_BYTES:
            await execute_sql(
                conn,
                """
                INSERT INTO aio_job_artifacts
                    (artifact_id, job_id, step_id, name, media_type, content, size_bytes, attempt_id, sha256)
                VALUES
                    (:artifact_id, :job_id, :step_id, :name, 'text/plain; charset=utf-8', :content, :size_bytes,
                     :attempt_id, :sha256)
                """,
                binds={
                    "artifact_id": uuid4().bytes,
                    "job_id": claimed.job_id.bytes,
                    "step_id": claimed.step_id.bytes,
                    "name": f"{claimed.node_name}.txt",
                    "content": result.text,
                    "size_bytes": len(content),
                    "attempt_id": claimed.attempt_id.bytes,
                    "sha256": hashlib.sha256(content).hexdigest(),
                },
                input_sizes={"content": oracledb.DB_TYPE_CLOB},
                ignored_error_codes=frozenset(),
            )
        await self._record_sandbox_logs(conn, claimed, result.logs)
        for artifact in result.artifacts:
            content_text = artifact["content"]
            content_expression = ":content" if content_text else "EMPTY_CLOB()"
            await execute_sql(
                conn,
                "INSERT INTO aio_job_artifacts (artifact_id, job_id, step_id, name, media_type, content, size_bytes, "
                "attempt_id, sha256) "
                "VALUES (:artifact_id, :job_id, :step_id, :name, 'text/plain; charset=utf-8', "
                f"{content_expression}, :size_bytes, :attempt_id, :sha256)",
                binds={
                    "artifact_id": uuid4().bytes,
                    "job_id": claimed.job_id.bytes,
                    "step_id": claimed.step_id.bytes,
                    "name": artifact["name"],
                    **({"content": content_text} if content_text else {}),
                    "size_bytes": len(content_text.encode("utf-8")),
                    "attempt_id": claimed.attempt_id.bytes,
                    "sha256": hashlib.sha256(content_text.encode("utf-8")).hexdigest(),
                },
                input_sizes={"content": oracledb.DB_TYPE_CLOB} if content_text else {},
                ignored_error_codes=frozenset(),
            )
        await jobs.record_event(
            conn,
            claimed.job_id,
            "STEP_SUCCEEDED",
            {
                "node_name": claimed.node_name,
                "attempt": claimed.attempt_number,
                "instruction_sha256": result.instruction_sha256,
            },
            step_id=claimed.step_id,
        )
        if claimed.snapshot["target"]["kind"] != "agent":
            for evaluation in claimed.snapshot["tasks"][claimed.node_name].get("evaluations", []):
                evaluation_id = uuid4()
                await execute_sql(
                    conn,
                    """
                    INSERT INTO aio_job_evaluations
                        (evaluation_id, job_id, step_id, definition_id, revision, status)
                    VALUES (:evaluation_id, :job_id, :step_id, :definition_id, :revision, 'QUEUED')
                    """,
                    binds={
                        "evaluation_id": evaluation_id.bytes,
                        "job_id": claimed.job_id.bytes,
                        "step_id": claimed.step_id.bytes,
                        "definition_id": evaluation["definition_id"],
                        "revision": evaluation["revision"],
                    },
                    ignored_error_codes=frozenset(),
                )
                await enqueue_work(
                    conn, QueueEnvelope(job_id=claimed.job_id, step_id=claimed.step_id, evaluation_id=evaluation_id)
                )
        if not is_pipeline:
            await execute_sql(
                conn,
                "UPDATE aio_jobs SET status = 'SUCCEEDED', output = :output, finished = SYSTIMESTAMP "
                "WHERE job_id = :job_id",
                binds={"job_id": claimed.job_id.bytes, "output": result.output},
                input_sizes={"output": oracledb.DB_TYPE_JSON},
                ignored_error_codes=frozenset(),
            )
            await jobs.record_event(conn, claimed.job_id, "JOB_SUCCEEDED", {})
            await conn.commit()
            return
        try:
            await self._advance_pipeline(conn, claimed, result.output)
        except StepExecutionError as exc:
            await execute_sql(
                conn,
                "ROLLBACK TO SAVEPOINT aio_before_pipeline_publication",
                ignored_error_codes=frozenset(),
            )
            await self._finish_failure(conn, claimed, exc)
            return
        await conn.commit()

    async def _process_evaluation(self, conn: oracledb.AsyncConnection, envelope: QueueEnvelope) -> None:
        from .evaluations import evaluate  # noqa: PLC0415

        assert envelope.evaluation_id is not None
        rows = await execute_sql(
            conn,
            """
            SELECT e.status, e.definition_id, e.revision, s.node_name,
                   JSON_SERIALIZE(s.input RETURNING CLOB), JSON_SERIALIZE(s.output RETURNING CLOB),
                   JSON_SERIALIZE(j.execution_snapshot RETURNING CLOB), u.status
              FROM aio_job_evaluations e
              JOIN aio_job_steps s ON s.step_id = e.step_id AND s.job_id = e.job_id
              JOIN aio_jobs j ON j.job_id = e.job_id
              JOIN aio_users u ON u.user_id = j.submitted_by_user_id
             WHERE e.evaluation_id = :evaluation_id AND e.job_id = :job_id AND e.step_id = :step_id
               FOR UPDATE OF e.status
            """,
            binds={
                "evaluation_id": envelope.evaluation_id.bytes,
                "job_id": envelope.job_id.bytes,
                "step_id": envelope.step_id.bytes,
            },
        )
        if not rows or rows[0][0] != "QUEUED":
            await conn.commit()
            return
        _, definition_id, revision, node, input_json, output_json, snapshot_json, user_status = rows[0]
        snapshot = json.loads(snapshot_json)
        definition = next(
            item
            for item in snapshot["tasks"][node]["evaluations"]
            if item["definition_id"] == definition_id and item["revision"] == int(revision)
        )
        if user_status != "ACTIVE":
            report = {"metrics": [], "error": "Submitting user is not active"}
            status = "FAILED"
        else:
            metrics = await evaluate(definition["metrics"], json.loads(input_json), json.loads(output_json))
            report = {"metrics": metrics}
            status = "FAILED" if any(item["status"] == "ERROR" for item in metrics) else "SUCCEEDED"
            owner = await execute_sql(
                conn,
                "SELECT u.status FROM aio_users u JOIN aio_jobs j ON j.submitted_by_user_id = u.user_id "
                "WHERE j.job_id = :job_id FOR UPDATE OF u.status",
                binds={"job_id": envelope.job_id.bytes},
            )
            if not owner or owner[0][0] != "ACTIVE":
                report = {"metrics": [], "error": "Submitting user is not active"}
                status = "FAILED"
        await execute_sql(
            conn,
            "UPDATE aio_job_evaluations SET status = :status, report = :report, finished = SYSTIMESTAMP "
            "WHERE evaluation_id = :evaluation_id AND status = 'QUEUED'",
            binds={"status": status, "report": report, "evaluation_id": envelope.evaluation_id.bytes},
            input_sizes={"report": oracledb.DB_TYPE_JSON},
            ignored_error_codes=frozenset(),
        )
        await jobs.record_event(
            conn,
            envelope.job_id,
            "EVALUATION_COMPLETED",
            {
                "evaluation_id": str(envelope.evaluation_id),
                "definition_id": definition_id,
                "status": status,
                "report": report,
            },
            step_id=envelope.step_id,
        )
        await conn.commit()

    async def _advance_pipeline(
        self,
        conn: oracledb.AsyncConnection,
        claimed: ClaimedStep,
        output: dict[str, Any],
    ) -> None:
        pipeline = PipelineDefinition.model_validate(claimed.snapshot["target"]["spec"])
        rows = await execute_sql(
            conn,
            "SELECT step_id, node_name, status, JSON_SERIALIZE(input RETURNING CLOB), "
            "JSON_SERIALIZE(output RETURNING CLOB) FROM aio_job_steps WHERE job_id = :job_id FOR UPDATE",
            binds={"job_id": claimed.job_id.bytes},
        )
        state = {
            row[1]: {
                "step_id": UUID(bytes=bytes(row[0])),
                "status": "SUCCEEDED" if row[1] == claimed.node_name else row[2],
                "input": json.loads(row[3]),
                "output": output if row[1] == claimed.node_name else json.loads(row[4]) if row[4] else None,
            }
            for row in rows or []
        }
        touched: set[str] = set()
        for edge in pipeline.edges:
            if edge.source == claimed.node_name:
                if edge.source_output not in output:
                    raise StepExecutionError(
                        "PIPELINE_MAPPING",
                        f"Output field {edge.source_output!r} is missing from pipeline node {claimed.node_name!r}",
                    )
                state[edge.target]["input"][edge.target_input] = output[edge.source_output]
                touched.add(edge.target)

        for target in touched:
            upstream = {edge.source for edge in pipeline.edges if edge.target == target and edge.source != "$input"}
            ready = all(state[source]["status"] == "SUCCEEDED" for source in upstream)
            await execute_sql(
                conn,
                "UPDATE aio_job_steps SET input = :input WHERE step_id = :step_id",
                binds={"step_id": state[target]["step_id"].bytes, "input": state[target]["input"]},
                input_sizes={"input": oracledb.DB_TYPE_JSON},
                ignored_error_codes=frozenset(),
            )
            if not ready or state[target]["status"] != "WAITING":
                continue
            task = TaskDefinition.model_validate(claimed.snapshot["tasks"][target]["spec"])
            validation_errors = list(Draft202012Validator(task.input_schema).iter_errors(state[target]["input"]))
            if validation_errors:
                raise StepExecutionError("PIPELINE_MAPPING", validation_errors[0].message)
            target_step_id = state[target]["step_id"]
            await execute_sql(
                conn,
                "UPDATE aio_job_steps SET status = 'QUEUED', queued = SYSTIMESTAMP "
                "WHERE step_id = :step_id AND status = 'WAITING'",
                binds={"step_id": target_step_id.bytes},
                ignored_error_codes=frozenset(),
            )
            await enqueue_work(conn, QueueEnvelope(job_id=claimed.job_id, step_id=target_step_id))
            await jobs.record_event(
                conn,
                claimed.job_id,
                "STEP_QUEUED",
                {"node_name": target},
                step_id=target_step_id,
            )
            state[target]["status"] = "QUEUED"

        if all(item["status"] == "SUCCEEDED" for item in state.values()):
            pipeline_output = {}
            for name, mapping in pipeline.outputs.items():
                node, _separator, field = mapping.partition(".")
                node_output = state[node]["output"]
                if not isinstance(node_output, dict) or field not in node_output:
                    raise StepExecutionError(
                        "PIPELINE_MAPPING",
                        f"Output field {field!r} is missing from pipeline node {node!r}",
                    )
                pipeline_output[name] = node_output[field]
            await execute_sql(
                conn,
                "UPDATE aio_jobs SET status = 'SUCCEEDED', output = :output, finished = SYSTIMESTAMP "
                "WHERE job_id = :job_id",
                binds={"job_id": claimed.job_id.bytes, "output": pipeline_output},
                input_sizes={"output": oracledb.DB_TYPE_JSON},
                ignored_error_codes=frozenset(),
            )
            await jobs.record_event(conn, claimed.job_id, "JOB_SUCCEEDED", {})
