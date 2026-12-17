"""Transactional deduplication for caller-supplied request keys."""

import hashlib
import json
from typing import Any
from uuid import UUID

import oracledb

from server.app.database.sql import execute_sql


class IdempotencyConflict(ValueError):
    """A key was already used for a different request."""


def request_hash(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


async def find_previous(user_id: UUID, operation: str, key: str, payload: Any) -> str | None:
    """Find a committed result before repeating mutable catalog validation."""
    from server.app.database.config import require_core_pool  # noqa: PLC0415

    async with require_core_pool().acquire() as conn:
        rows = await execute_sql(
            conn,
            "SELECT request_hash, result_id FROM aio_automation_requests "
            "WHERE user_id=:user_id AND operation=:operation AND key_hash=:key_hash",
            {"user_id": user_id.bytes, "operation": operation, "key_hash": hashlib.sha256(key.encode()).hexdigest()},
            max_rows=1,
        )
    if not rows:
        return None
    if rows[0][0] != request_hash(payload):
        raise IdempotencyConflict("Idempotency key was already used for a different request")
    return str(rows[0][1])


async def reserve(conn, user_id: UUID, operation: str, key: str, payload: Any, result_id: str) -> str:
    """Reserve a key in the caller's transaction or return the previous result ID."""
    key_digest = hashlib.sha256(key.encode()).hexdigest()
    digest = request_hash(payload)
    binds = {
        "user_id": user_id.bytes,
        "operation": operation,
        "key_hash": key_digest,
        "request_hash": digest,
        "result_id": result_id,
    }
    try:
        await execute_sql(
            conn,
            "INSERT INTO aio_automation_requests "
            "(user_id, operation, key_hash, request_hash, result_id) "
            "VALUES (:user_id, :operation, :key_hash, :request_hash, :result_id)",
            binds,
            ignored_error_codes=frozenset(),
        )
        return result_id
    except oracledb.IntegrityError as exc:
        if not exc.args or getattr(exc.args[0], "code", None) != 1:
            raise
    rows = await execute_sql(
        conn,
        "SELECT request_hash, result_id FROM aio_automation_requests "
        "WHERE user_id=:user_id AND operation=:operation AND key_hash=:key_hash",
        {key: binds[key] for key in ("user_id", "operation", "key_hash")},
        max_rows=1,
    )
    if not rows or rows[0][0] != digest:
        raise IdempotencyConflict("Idempotency key was already used for a different request")
    return str(rows[0][1])
