"""User-owned schedule definitions and Oracle Scheduler calendar previews."""

import json
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import oracledb
from pydantic import BaseModel, ConfigDict, Field, field_validator

from server.app.database.config import require_core_pool
from server.app.database.sql import execute_sql

from .calendar import next_fire, parse_cron
from .jobs import JobSubmissionError, _build_snapshot, _validate_instance
from .schemas import AgentDefinition, PipelineDefinition, TaskDefinition


class ScheduleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=255)
    target_definition_id: str = Field(min_length=1, max_length=64)
    target_revision: int | None = Field(default=None, gt=0)
    cron_expression: str = Field(min_length=1, max_length=255)
    timezone: str = Field(min_length=1, max_length=128)
    input: dict = Field(default_factory=dict)
    enabled: bool = True
    misfire_policy: Literal["skip", "run_once", "catch_up"] = "skip"
    catch_up_limit: int = Field(default=1, ge=1, le=100)
    notify_states: tuple[Literal["SUCCEEDED", "FAILED", "CANCELLED"], ...] = ()

    @field_validator("cron_expression")
    @classmethod
    def cron_valid(cls, value: str) -> str:
        parse_cron(value)
        return value

    @field_validator("timezone")
    @classmethod
    def timezone_valid(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("Schedule timezone must be an IANA timezone") from exc
        return value


class Schedule(ScheduleInput):
    schedule_id: UUID
    owner_user_id: UUID
    next_run_at: datetime
    last_error: str | None
    created: datetime
    updated: datetime


class ScheduleNotFoundError(LookupError):
    """Schedule is missing or inaccessible to the caller."""


def _row(row) -> Schedule:
    return Schedule(
        schedule_id=UUID(bytes=bytes(row[0])),
        owner_user_id=UUID(bytes=bytes(row[1])),
        name=row[2],
        target_definition_id=row[3],
        target_revision=int(row[4]),
        cron_expression=row[5],
        timezone=row[6],
        input=json.loads(row[7]) if isinstance(row[7], str) else row[7],
        enabled=bool(row[8]),
        misfire_policy=row[9],
        catch_up_limit=int(row[10]),
        next_run_at=row[11].replace(tzinfo=UTC),
        notify_states=tuple(json.loads(row[12]) if isinstance(row[12], str) else row[12]),
        last_error=row[13],
        created=row[14],
        updated=row[15],
    )


_SELECT = (
    "SELECT schedule_id, owner_user_id, name, target_definition_id, target_revision, cron_expression, timezone, "
    "input, enabled, misfire_policy, catch_up_limit, SYS_EXTRACT_UTC(next_run_at), notify_states, "
    "last_error, created, updated FROM aio_schedules"
)


async def list_schedules(user_id: UUID, *, is_admin: bool, limit: int = 200, offset: int = 0) -> list[Schedule]:
    pool = require_core_pool()
    async with pool.acquire() as conn:
        rows = await execute_sql(
            conn,
            _SELECT
            + ("" if is_admin else " WHERE owner_user_id = :owner")
            + " ORDER BY created DESC, schedule_id DESC OFFSET :offset ROWS FETCH NEXT :limit ROWS ONLY",
            {"limit": limit, "offset": offset, **({} if is_admin else {"owner": user_id.bytes})},
            max_rows=limit,
        )
    return [_row(row) for row in rows or []]


async def get_schedule(schedule_id: UUID, user_id: UUID, *, is_admin: bool) -> Schedule:
    pool = require_core_pool()
    async with pool.acquire() as conn:
        rows = await execute_sql(
            conn,
            _SELECT + " WHERE schedule_id = :id" + ("" if is_admin else " AND owner_user_id = :owner"),
            {"id": schedule_id.bytes, **({} if is_admin else {"owner": user_id.bytes})},
            max_rows=1,
        )
    if not rows:
        raise ScheduleNotFoundError("Schedule was not found")
    return _row(rows[0])


async def save_schedule(
    body: ScheduleInput, user_id: UUID, roles: frozenset[str], *, schedule_id: UUID | None = None
) -> Schedule:
    pool = require_core_pool()
    new_id = schedule_id or uuid4()
    async with pool.acquire() as conn:
        previous_autocommit = conn.autocommit
        conn.autocommit = False
        try:
            owner = user_id
            if schedule_id:
                is_admin = "admin" in roles
                rows = await execute_sql(
                    conn,
                    "SELECT owner_user_id FROM aio_schedules WHERE schedule_id = :id"
                    + ("" if is_admin else " AND owner_user_id = :owner")
                    + " FOR UPDATE",
                    {"id": new_id.bytes, **({} if is_admin else {"owner": user_id.bytes})},
                )
                if not rows:
                    raise ScheduleNotFoundError("Schedule was not found")
                owner = UUID(bytes=bytes(rows[0][0]))
            users = await execute_sql(
                conn, "SELECT role, status FROM aio_users WHERE user_id = :id", {"id": owner.bytes}, max_rows=1
            )
            if not users or str(users[0][1]).upper() != "ACTIVE":
                raise JobSubmissionError("Schedule owner is not active")
            owner_roles = frozenset({str(users[0][0]).lower()})
            snapshot, spec, revision, _kind = await _build_snapshot(
                conn, body.target_definition_id, body.target_revision, owner, owner_roles
            )
            if len(json.dumps(body.input, ensure_ascii=False).encode()) > 1024 * 1024:
                raise JobSubmissionError("Schedule input exceeds the 1 MB limit")
            if isinstance(spec, AgentDefinition):
                if set(body.input) != {"prompt"} or not isinstance(body.input.get("prompt"), str):
                    raise JobSubmissionError("Direct agent input must contain only a prompt string")
            elif isinstance(spec, (TaskDefinition, PipelineDefinition)):
                _validate_instance(body.input, spec.input_schema, "input")
            del snapshot
            clock = await execute_sql(conn, "SELECT SYS_EXTRACT_UTC(SYSTIMESTAMP) FROM dual", max_rows=1)
            if not clock:
                raise RuntimeError("Database clock is unavailable")
            next_run = await next_fire(conn, body.cron_expression, body.timezone, clock[0][0].replace(tzinfo=UTC))
            binds = {
                "id": new_id.bytes,
                "owner": owner.bytes,
                "name": body.name,
                "target": body.target_definition_id,
                "revision": revision,
                "cron": body.cron_expression,
                "timezone": body.timezone,
                "input": body.input,
                "enabled": body.enabled,
                "policy": body.misfire_policy,
                "limit": body.catch_up_limit,
                "next_run": next_run,
                "states": list(body.notify_states),
            }
            if schedule_id:
                sql = (
                    "UPDATE aio_schedules SET name=:name, target_definition_id=:target, target_revision=:revision, "
                    "cron_expression=:cron, timezone=:timezone, input=:input, enabled=:enabled, "
                    "misfire_policy=:policy, catch_up_limit=:limit, next_run_at=:next_run, notify_states=:states, "
                    "last_error=NULL, updated=SYSTIMESTAMP WHERE schedule_id=:id AND owner_user_id=:owner"
                )
            else:
                sql = (
                    "INSERT INTO aio_schedules (schedule_id, owner_user_id, name, target_definition_id, "
                    "target_revision, cron_expression, timezone, input, enabled, misfire_policy, catch_up_limit, "
                    "next_run_at, notify_states) VALUES (:id, :owner, :name, :target, :revision, :cron, :timezone, "
                    ":input, :enabled, :policy, :limit, :next_run, :states)"
                )
            await execute_sql(
                conn,
                sql,
                binds,
                input_sizes={
                    "input": oracledb.DB_TYPE_JSON,
                    "states": oracledb.DB_TYPE_JSON,
                    "next_run": oracledb.DB_TYPE_TIMESTAMP_TZ,
                },
                ignored_error_codes=frozenset(),
            )
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise
        finally:
            conn.autocommit = previous_autocommit
    return await get_schedule(new_id, user_id, is_admin="admin" in roles)


async def delete_schedule(schedule_id: UUID, user_id: UUID, *, is_admin: bool) -> None:
    pool = require_core_pool()
    async with pool.acquire() as conn, conn.cursor() as cursor:
        await cursor.execute(
            "DELETE FROM aio_schedules WHERE schedule_id=:id" + ("" if is_admin else " AND owner_user_id=:owner"),
            {"id": schedule_id.bytes, **({} if is_admin else {"owner": user_id.bytes})},
        )
        if not cursor.rowcount:
            await conn.rollback()
            raise ScheduleNotFoundError("Schedule was not found")
        await conn.commit()
