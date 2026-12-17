"""Consume Oracle Scheduler wakeups and atomically submit due jobs."""

import json
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import oracledb

from server.app.automation.telemetry import operation
from server.app.database.sql import execute_sql

from .calendar import next_fire
from .job_schemas import JobSubmit
from .jobs import enqueue_job_in_transaction

LOGGER = logging.getLogger(__name__)
_MAX_DUE_PER_TICK = 50
_MISFIRE_GRACE = timedelta(seconds=60)


@operation("schedule.process")
async def process_due_schedules(conn: oracledb.AsyncConnection, *, now: datetime | None = None) -> int:
    """Claim due schedules; the caller commits jobs, schedule updates, and the wakeup together."""
    if now is None:
        clock = await execute_sql(conn, "SELECT SYS_EXTRACT_UTC(SYSTIMESTAMP) FROM dual", max_rows=1)
        if not clock:
            raise RuntimeError("Database clock is unavailable")
        now = clock[0][0].replace(tzinfo=UTC)
    assert now is not None
    instant = now.astimezone(UTC)
    async with conn.cursor() as cursor:
        cursor.setinputsizes(now=oracledb.DB_TYPE_TIMESTAMP_TZ)
        await cursor.execute(
            "SELECT schedule_id, owner_user_id, target_definition_id, target_revision, input, "
            "cron_expression, timezone, misfire_policy, catch_up_limit, SYS_EXTRACT_UTC(next_run_at), notify_states "
            "FROM aio_schedules WHERE enabled = TRUE AND next_run_at <= :now FOR UPDATE SKIP LOCKED",
            {"now": instant},
        )
        rows = await cursor.fetchmany(_MAX_DUE_PER_TICK)
    processed = 0
    for schedule_id, owner_id, target, revision, raw_input, cron, zone, policy, catch_up_limit, due, raw_states in rows:
        sid, owner = UUID(bytes=bytes(schedule_id)), UUID(bytes=bytes(owner_id))
        due_at = due.replace(tzinfo=UTC)
        await execute_sql(conn, "SAVEPOINT aio_schedule_before", ignored_error_codes=frozenset())
        try:
            users = await execute_sql(
                conn,
                "SELECT role, status FROM aio_users WHERE user_id=:id FOR UPDATE",
                {"id": owner.bytes},
                max_rows=1,
                ignored_error_codes=frozenset(),
            )
            if not users or str(users[0][1]).upper() != "ACTIVE" or str(users[0][0]).upper() not in {"ADMIN", "MEMBER"}:
                await execute_sql(
                    conn,
                    "UPDATE aio_schedules SET enabled=FALSE, last_error=:error, updated=SYSTIMESTAMP "
                    "WHERE schedule_id=:id",
                    {"id": sid.bytes, "error": "Schedule owner is not active"},
                )
                processed += 1
                continue
            roles = frozenset({str(users[0][0]).lower()})
            input_data = json.loads(raw_input) if isinstance(raw_input, str) else raw_input
            states = json.loads(raw_states) if isinstance(raw_states, str) else raw_states
            scheduled = []
            if policy == "skip":
                if instant - due_at <= _MISFIRE_GRACE:
                    scheduled.append(due_at)
            elif policy == "run_once":
                scheduled.append(due_at)
            else:
                current = due_at
                while current <= instant and len(scheduled) < int(catch_up_limit):
                    scheduled.append(current)
                    current = await next_fire(conn, cron, zone, current)
            next_run = await next_fire(conn, cron, zone, instant)
            for when in scheduled:
                job_id = uuid4()
                await enqueue_job_in_transaction(
                    conn,
                    JobSubmit(
                        target_definition_id=target,
                        target_revision=int(revision),
                        input=input_data,
                        notify_states=tuple(states),
                    ),
                    owner,
                    roles,
                    job_id=job_id,
                )
                await execute_sql(
                    conn,
                    "INSERT INTO aio_schedule_fires (schedule_id, scheduled_for, job_id) "
                    "VALUES (:schedule, :due, :job)",
                    {"schedule": sid.bytes, "due": when.replace(tzinfo=None), "job": job_id.bytes},
                    ignored_error_codes=frozenset(),
                )
            await execute_sql(
                conn,
                "UPDATE aio_schedules SET next_run_at=:next_run, last_error=NULL, updated=SYSTIMESTAMP "
                "WHERE schedule_id=:id",
                {"id": sid.bytes, "next_run": next_run},
                input_sizes={"next_run": oracledb.DB_TYPE_TIMESTAMP_TZ},
                ignored_error_codes=frozenset(),
            )
        except Exception as exc:
            await execute_sql(conn, "ROLLBACK TO SAVEPOINT aio_schedule_before", ignored_error_codes=frozenset())
            LOGGER.warning("Schedule execution failed; category=%s", type(exc).__name__)
            try:
                next_run = await next_fire(conn, cron, zone, instant)
                await execute_sql(
                    conn,
                    "UPDATE aio_schedules SET next_run_at=:next_run, last_error=:error, updated=SYSTIMESTAMP "
                    "WHERE schedule_id=:id",
                    {
                        "id": sid.bytes,
                        "next_run": next_run,
                        "error": "Schedule could not submit a job; check its definition and resources",
                    },
                    input_sizes={"next_run": oracledb.DB_TYPE_TIMESTAMP_TZ},
                    ignored_error_codes=frozenset(),
                )
            except Exception:
                await execute_sql(
                    conn,
                    "UPDATE aio_schedules SET last_error=:error, updated=SYSTIMESTAMP WHERE schedule_id=:id",
                    {"id": sid.bytes, "error": "Schedule calendar or database is unavailable"},
                    ignored_error_codes=frozenset(),
                )
        processed += 1
    return processed
