"""Durable, user-owned in-application notifications."""

from datetime import datetime
from typing import Protocol
from uuid import UUID

from pydantic import BaseModel

from server.app.database.config import require_core_pool
from server.app.database.sql import execute_sql


class Notification(BaseModel):
    notification_id: UUID
    owner_user_id: UUID
    job_id: UUID
    event_type: str
    created: datetime
    read_at: datetime | None


class NotificationChannel(Protocol):
    """Contract for a future delivery channel; the in-app inbox is delivered transactionally by Oracle."""

    async def deliver(self, notification: Notification) -> None:
        """Deliver a notification or raise an error for a failed attempt."""
        ...


class NotificationList(BaseModel):
    items: tuple[Notification, ...]
    unread_count: int


class NotificationNotFoundError(LookupError):
    """The notification does not exist in the caller's visible scope."""


async def list_notifications(
    user_id: UUID, *, is_admin: bool = False, include_all: bool = False, limit: int = 200, offset: int = 0
) -> NotificationList:
    if include_all and not is_admin:
        raise PermissionError("Only administrators may view other users' notifications")
    predicate = "1=1" if include_all else "owner_user_id = :user_id"
    binds = {} if include_all else {"user_id": user_id.bytes}
    pool = require_core_pool()
    async with pool.acquire() as conn:
        rows = await execute_sql(
            conn,
            f"SELECT notification_id, owner_user_id, job_id, event_type, created, read_at "
            f"FROM aio_notifications WHERE {predicate} ORDER BY created DESC, notification_id DESC "
            "OFFSET :offset ROWS FETCH NEXT :limit ROWS ONLY",
            {**binds, "limit": limit, "offset": offset},
            max_rows=limit,
        )
        counts = await execute_sql(
            conn, f"SELECT COUNT(*) FROM aio_notifications WHERE {predicate} AND read_at IS NULL", binds, max_rows=1
        )
    return NotificationList(
        items=tuple(
            Notification(
                notification_id=UUID(bytes=bytes(row[0])),
                owner_user_id=UUID(bytes=bytes(row[1])),
                job_id=UUID(bytes=bytes(row[2])),
                event_type=row[3],
                created=row[4],
                read_at=row[5],
            )
            for row in rows or []
        ),
        unread_count=int(counts[0][0]) if counts else 0,
    )


async def mark_read(notification_id: UUID, user_id: UUID, *, is_admin: bool = False) -> None:
    pool = require_core_pool()
    async with pool.acquire() as conn, conn.cursor() as cursor:
        owner_clause = "" if is_admin else "AND owner_user_id = :user_id"
        await cursor.execute(
            f"UPDATE aio_notifications SET read_at = COALESCE(read_at, SYSTIMESTAMP) "
            f"WHERE notification_id = :notification_id {owner_clause}",
            {"notification_id": notification_id.bytes, **({} if is_admin else {"user_id": user_id.bytes})},
        )
        if not cursor.rowcount:
            await conn.rollback()
            raise NotificationNotFoundError("Notification was not found")
        await conn.commit()
