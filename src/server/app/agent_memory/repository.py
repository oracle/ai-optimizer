"""CORE repositories for memory-store metadata and active thread pointers."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import oracledb

from server.app.database.sql import execute_sql

from .schemas import MemoryEmbeddingModel, MemoryStoreConfig

_STORE_COLUMNS = (
    "memory_store_id, alias, description, search_strategy, embedding_provider, "
    "embedding_model_id, embedding_dimension, created_by, created"
)


class MemoryStoreMetadataConflictError(RuntimeError):
    """Raised when persisted metadata conflicts with an immutable store contract."""


class ActiveThreadConflictError(RuntimeError):
    """Raised when a caller rotates a stale active-thread version."""


@dataclass(frozen=True)
class ActiveMemoryThread:
    """Cluster-wide pointer to a user's active thread in one memory store."""

    user_id: UUID
    memory_store_id: str
    thread_id: str
    version: int
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class RetentionReadiness:
    """Logical-expiry and managed physical-cleanup readiness."""

    logical_expiry_available: bool
    physical_purge_available: bool


@dataclass(frozen=True)
class MemoryStorageUsage:
    """Aggregate Agent Memory schema footprint without record contents."""

    segment_count: int
    bytes_allocated: int


@dataclass(frozen=True)
class PendingMemoryTurn:
    """A completed turn awaiting idempotent Agent Memory persistence."""

    turn_id: UUID
    user_id: UUID
    memory_store_id: str
    thread_id: str
    user_content: str
    assistant_content: str
    history_enabled: bool
    assistant_metadata: dict[str, Any]
    attempts: int = 0


def _store_from_row(row: tuple) -> MemoryStoreConfig:
    provider, model_id = row[4], row[5]
    embedding_model = None
    if provider is not None or model_id is not None:
        embedding_model = MemoryEmbeddingModel(provider=provider, id=model_id)
    created_by = UUID(bytes=bytes(row[7])) if row[7] is not None else None
    return MemoryStoreConfig(
        memory_store_id=row[0],
        alias=row[1],
        description=row[2],
        embedding_model=embedding_model,
        embedding_dimension=row[6],
        created_by=created_by,
        created_at=row[8],
    )


async def list_memory_stores(conn: oracledb.AsyncConnection) -> list[MemoryStoreConfig]:
    """Discover application-owned Agent Memory stores from CORE."""
    rows = await execute_sql(
        conn,
        f"SELECT {_STORE_COLUMNS} FROM aio_memory_stores ORDER BY alias, memory_store_id",
    )
    return [_store_from_row(row) for row in rows or []]


async def get_memory_store(
    conn: oracledb.AsyncConnection,
    memory_store_id: str,
) -> MemoryStoreConfig | None:
    """Load one store by its generated identifier."""
    rows = await execute_sql(
        conn,
        f"SELECT {_STORE_COLUMNS} FROM aio_memory_stores WHERE memory_store_id = :memory_store_id",
        {"memory_store_id": memory_store_id},
        max_rows=1,
    )
    return _store_from_row(rows[0]) if rows else None


def _same_store_contract(left: MemoryStoreConfig, right: MemoryStoreConfig) -> bool:
    return (
        left.memory_store_id == right.memory_store_id
        and left.alias == right.alias
        and left.description == right.description
        and left.search_strategy == right.search_strategy
        and left.embedding_model == right.embedding_model
        and left.embedding_dimension == right.embedding_dimension
        and left.created_by == right.created_by
    )


async def register_memory_store(conn: oracledb.AsyncConnection, store: MemoryStoreConfig) -> MemoryStoreConfig:
    """Persist a new store without mutating an existing store contract."""
    model = store.embedding_model
    try:
        await execute_sql(
            conn,
            "INSERT INTO aio_memory_stores (memory_store_id, alias, description, search_strategy, "
            "embedding_provider, embedding_model_id, embedding_dimension, created_by, created, updated) "
            "VALUES (:memory_store_id, :alias, :description, :search_strategy, :embedding_provider, "
            ":embedding_model_id, :embedding_dimension, :created_by, :created, SYSTIMESTAMP)",
            {
                "memory_store_id": store.memory_store_id,
                "alias": store.alias,
                "description": store.description,
                "search_strategy": store.search_strategy.upper(),
                "embedding_provider": model.provider if model else None,
                "embedding_model_id": model.id if model else None,
                "embedding_dimension": store.embedding_dimension,
                "created_by": store.created_by.bytes if store.created_by else None,
                "created": store.created_at,
            },
        )
        await conn.commit()
    except oracledb.IntegrityError:
        await conn.rollback()

    persisted = await get_memory_store(conn, store.memory_store_id)
    if persisted is None or not _same_store_contract(persisted, store):
        raise MemoryStoreMetadataConflictError("Memory store metadata conflicts with an existing store")
    return persisted


async def delete_memory_store(conn: oracledb.AsyncConnection, memory_store_id: str) -> None:
    """Delete one application-owned memory-store definition and its dependent state."""
    await execute_sql(
        conn,
        "DELETE FROM aio_memory_stores WHERE memory_store_id = :memory_store_id",
        {"memory_store_id": memory_store_id},
    )
    await conn.commit()


async def inspect_retention_readiness(conn: oracledb.AsyncConnection) -> RetentionReadiness:
    """Report whether the SDK's expired-record purge job exists and is enabled."""
    rows = await execute_sql(
        conn,
        "SELECT enabled FROM user_scheduler_jobs WHERE comments = 'OracleAgentMemory expired-record purge'",
    )
    return RetentionReadiness(
        logical_expiry_available=True,
        physical_purge_available=any(str(row[0]).upper() == "TRUE" for row in rows or []),
    )


async def inspect_memory_storage_usage(conn: oracledb.AsyncConnection) -> MemoryStorageUsage:
    """Return aggregate bytes for Agent Memory-managed and application metadata segments."""
    rows = await execute_sql(
        conn,
        "WITH memory_prefixes AS ("
        "  SELECT SUBSTR(table_name, 1, LENGTH(table_name) - LENGTH('MEMORY')) AS prefix "
        "  FROM user_tab_columns GROUP BY table_name HAVING "
        "    COUNT(DISTINCT CASE WHEN column_name IN ('RECORD_ID', 'MEMORY_TYPE', 'EXPIRES_AT') "
        "      THEN column_name END) = 3"
        "), memory_tables AS ("
        "  SELECT tables.table_name FROM user_tables tables JOIN memory_prefixes prefixes ON "
        "    tables.table_name IN ("
        "      prefixes.prefix || 'ORACLEAGENTMEMORY_SCHEMA_META', prefixes.prefix || 'THREAD', "
        "      prefixes.prefix || 'ACTOR_PROFILE', prefixes.prefix || 'MESSAGE', "
        "      prefixes.prefix || 'DOCUMENT', prefixes.prefix || 'MEMORY', "
        "      prefixes.prefix || 'THREAD_SUMMARY', prefixes.prefix || 'MEMORY_LINK', "
        "      prefixes.prefix || 'RECORD_CHUNKS'"
        "    )"
        "  UNION SELECT table_name FROM user_tables "
        "    WHERE SUBSTR(table_name, 1, 11) = 'AIO_MEMORY_' "
        "       OR SUBSTR(table_name, 1, 13) = 'AGENT_MEMORY_'"
        "), memory_segments AS ("
        "  SELECT table_name AS segment_name FROM memory_tables "
        "  UNION SELECT index_name FROM user_indexes JOIN memory_tables USING (table_name) "
        "  UNION SELECT segment_name FROM user_lobs JOIN memory_tables USING (table_name) "
        "  UNION SELECT index_name FROM user_lobs JOIN memory_tables USING (table_name)"
        ") SELECT COUNT(DISTINCT segments.segment_name), COALESCE(SUM(segments.bytes), 0) "
        "FROM user_segments segments JOIN memory_segments memory "
        "ON memory.segment_name = segments.segment_name",
        max_rows=1,
    )
    count, allocated = rows[0] if rows else (0, 0)
    return MemoryStorageUsage(segment_count=int(count), bytes_allocated=int(allocated))


def _active_thread_from_row(row: tuple) -> ActiveMemoryThread:
    return ActiveMemoryThread(
        user_id=UUID(bytes=bytes(row[0])),
        memory_store_id=row[1],
        thread_id=row[2],
        version=int(row[3]),
        created_at=row[4],
        updated_at=row[5],
    )


async def get_or_create_active_thread(
    conn: oracledb.AsyncConnection,
    user_id: UUID,
    memory_store_id: str,
) -> ActiveMemoryThread:
    """Resolve one active pointer, tolerating concurrent first use by replicas."""
    candidate = str(uuid4())
    await execute_sql(
        conn,
        "BEGIN "
        "  INSERT INTO aio_memory_active_threads (user_id, memory_store_id, thread_id, version) "
        "  VALUES (:user_id, :memory_store_id, :thread_id, 1); "
        "EXCEPTION WHEN DUP_VAL_ON_INDEX THEN NULL; END;",
        {"user_id": user_id.bytes, "memory_store_id": memory_store_id, "thread_id": candidate},
    )
    await conn.commit()
    rows = await execute_sql(
        conn,
        "SELECT user_id, memory_store_id, thread_id, version, created, updated "
        "FROM aio_memory_active_threads WHERE user_id = :user_id AND memory_store_id = :memory_store_id",
        {"user_id": user_id.bytes, "memory_store_id": memory_store_id},
        max_rows=1,
    )
    if not rows:
        raise RuntimeError("Active memory thread could not be resolved")
    return _active_thread_from_row(rows[0])


async def get_last_active_memory_store(conn: oracledb.AsyncConnection, user_id: UUID) -> str | None:
    """Return the store most recently selected by this application user."""
    rows = await execute_sql(
        conn,
        "SELECT memory_store_id FROM aio_memory_active_threads "
        "WHERE user_id = :user_id ORDER BY updated DESC, created DESC FETCH FIRST 1 ROW ONLY",
        {"user_id": user_id.bytes},
        max_rows=1,
    )
    return str(rows[0][0]) if rows else None


async def lock_active_thread(conn: oracledb.AsyncConnection, active: ActiveMemoryThread) -> None:
    """Lock the selected pointer during a write and reject a concurrent rotation."""
    try:
        rows = await execute_sql(
            conn,
            "SELECT thread_id, version FROM aio_memory_active_threads "
            "WHERE user_id = :user_id AND memory_store_id = :memory_store_id FOR UPDATE NOWAIT",
            {"user_id": active.user_id.bytes, "memory_store_id": active.memory_store_id},
            max_rows=1,
            ignored_error_codes=frozenset(),
        )
    except oracledb.DatabaseError as exc:
        if exc.args and getattr(exc.args[0], "code", None) == 54:
            raise ActiveThreadConflictError("Conversation changed; retry with current history") from None
        raise
    if not rows or rows[0] != (active.thread_id, active.version):
        raise ActiveThreadConflictError("Conversation changed; retry with current history")


async def rotate_active_thread(
    conn: oracledb.AsyncConnection,
    user_id: UUID,
    memory_store_id: str,
    *,
    expected_version: int | None = None,
    resume_thread_id: str | None = None,
) -> ActiveMemoryThread:
    """Atomically point to a new or previously verified thread."""
    binds = {"user_id": user_id.bytes, "memory_store_id": memory_store_id}
    try:
        # Versioned rotations must fail immediately if another caller holds
        # the row lock. A blocking SELECT FOR UPDATE can resume from a pre-wait
        # snapshot on some Oracle timings, allowing both callers to accept the
        # same version. Unversioned rotations retain their existing wait behavior.
        rows = await execute_sql(
            conn,
            "SELECT user_id, memory_store_id, thread_id, version, created, updated "
            "FROM aio_memory_active_threads "
            "WHERE user_id = :user_id AND memory_store_id = :memory_store_id FOR UPDATE"
            + (" NOWAIT" if expected_version is not None else ""),
            binds,
            max_rows=1,
            ignored_error_codes=frozenset(),
        )
    except oracledb.DatabaseError as exc:
        if exc.args and getattr(exc.args[0], "code", None) == 54:
            raise ActiveThreadConflictError("Active memory thread changed; retry with the current version") from None
        raise
    if not rows:
        if expected_version is not None:
            raise ActiveThreadConflictError("Active conversation is no longer available")
        return await get_or_create_active_thread(conn, user_id, memory_store_id)

    current = _active_thread_from_row(rows[0])
    if expected_version is not None and current.version != expected_version:
        await conn.rollback()
        raise ActiveThreadConflictError("Active memory thread changed; retry with the current version")

    thread_id = resume_thread_id or str(uuid4())
    await execute_sql(
        conn,
        "UPDATE aio_memory_active_threads "
        "SET thread_id = :thread_id, version = version + 1, updated = SYSTIMESTAMP "
        "WHERE user_id = :user_id AND memory_store_id = :memory_store_id",
        {**binds, "thread_id": thread_id},
    )
    updated_rows = await execute_sql(
        conn,
        "SELECT user_id, memory_store_id, thread_id, version, created, updated "
        "FROM aio_memory_active_threads WHERE user_id = :user_id AND memory_store_id = :memory_store_id",
        binds,
        max_rows=1,
    )
    if not updated_rows:
        raise RuntimeError("Rotated active memory thread could not be resolved")
    await conn.commit()
    return _active_thread_from_row(updated_rows[0])


async def lock_user_memory_state(
    conn: oracledb.AsyncConnection,
    user_id: UUID,
    memory_store_ids: Sequence[str],
) -> None:
    """Serialize complete user deletion with active-thread turn writers."""
    for memory_store_id in memory_store_ids:
        active = await get_or_create_active_thread(conn, user_id, memory_store_id)
        await lock_active_thread(conn, active)


async def delete_user_memory_state(conn: oracledb.AsyncConnection, user_id: UUID) -> None:
    """Delete all application-owned memory state in one transaction."""
    await execute_sql(
        conn,
        "DELETE FROM aio_memory_pending_turns WHERE user_id = :user_id",
        {"user_id": user_id.bytes},
        ignored_error_codes=frozenset(),
    )
    await execute_sql(
        conn,
        "DELETE FROM aio_memory_active_threads WHERE user_id = :user_id",
        {"user_id": user_id.bytes},
        ignored_error_codes=frozenset(),
    )
    await conn.commit()


def _pending_turn_from_row(row: tuple) -> PendingMemoryTurn:
    payload = dict(row[4])
    return PendingMemoryTurn(
        turn_id=UUID(bytes=bytes(row[0])),
        user_id=UUID(bytes=bytes(row[1])),
        memory_store_id=row[2],
        thread_id=row[3],
        user_content=payload["user_content"],
        assistant_content=payload["assistant_content"],
        history_enabled=payload["history_enabled"],
        assistant_metadata=payload.get("assistant_metadata", {}),
        attempts=int(row[5]),
    )


async def save_pending_turn(conn: oracledb.AsyncConnection, turn: PendingMemoryTurn) -> None:
    """Persist an idempotent retry record before writing to Agent Memory."""
    await execute_sql(
        conn,
        "BEGIN "
        "  INSERT INTO aio_memory_pending_turns "
        "    (turn_id, user_id, memory_store_id, thread_id, payload) "
        "  VALUES (:turn_id, :user_id, :memory_store_id, :thread_id, :payload); "
        "EXCEPTION WHEN DUP_VAL_ON_INDEX THEN NULL; END;",
        {
            "turn_id": turn.turn_id.bytes,
            "user_id": turn.user_id.bytes,
            "memory_store_id": turn.memory_store_id,
            "thread_id": turn.thread_id,
            "payload": {
                "user_content": turn.user_content,
                "assistant_content": turn.assistant_content,
                "history_enabled": turn.history_enabled,
                "assistant_metadata": turn.assistant_metadata,
            },
        },
        input_sizes={"payload": oracledb.DB_TYPE_JSON},
    )
    await conn.commit()


async def list_pending_turns(
    conn: oracledb.AsyncConnection,
    user_id: UUID,
    memory_store_id: str,
    *,
    limit: int = 10,
) -> list[PendingMemoryTurn]:
    """Return a bounded batch of retry records for one authenticated store."""
    rows = await execute_sql(
        conn,
        "SELECT turn_id, user_id, memory_store_id, thread_id, payload, attempts "
        "FROM aio_memory_pending_turns "
        "WHERE user_id = :user_id AND memory_store_id = :memory_store_id "
        "ORDER BY created FETCH FIRST :limit ROWS ONLY",
        {"user_id": user_id.bytes, "memory_store_id": memory_store_id, "limit": limit},
    )
    return [_pending_turn_from_row(row) for row in rows or []]


async def mark_pending_turn_attempt(conn: oracledb.AsyncConnection, turn_id: UUID) -> None:
    """Record an unsuccessful retry without storing an exception detail."""
    await execute_sql(
        conn,
        "UPDATE aio_memory_pending_turns SET attempts = attempts + 1, updated = SYSTIMESTAMP WHERE turn_id = :turn_id",
        {"turn_id": turn_id.bytes},
    )
    await conn.commit()


async def delete_pending_turn(conn: oracledb.AsyncConnection, turn_id: UUID) -> None:
    """Remove a retry record after its deterministic write succeeds."""
    await execute_sql(
        conn,
        "DELETE FROM aio_memory_pending_turns WHERE turn_id = :turn_id",
        {"turn_id": turn_id.bytes},
    )
    await conn.commit()


async def delete_pending_turns_for_thread(
    conn: oracledb.AsyncConnection,
    user_id: UUID,
    memory_store_id: str,
    thread_id: str,
) -> None:
    """Discard retry records when their owning conversation is forgotten."""
    await execute_sql(
        conn,
        "DELETE FROM aio_memory_pending_turns "
        "WHERE user_id = :user_id AND memory_store_id = :memory_store_id AND thread_id = :thread_id",
        {"user_id": user_id.bytes, "memory_store_id": memory_store_id, "thread_id": thread_id},
    )
