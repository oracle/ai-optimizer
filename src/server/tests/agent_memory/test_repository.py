"""Tests for Agent Memory CORE repositories."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import oracledb
import pytest

from server.app.agent_memory.repository import (
    ActiveThreadConflictError,
    PendingMemoryTurn,
    delete_pending_turn,
    get_last_active_memory_store,
    get_or_create_active_thread,
    inspect_memory_storage_usage,
    inspect_retention_readiness,
    list_memory_stores,
    list_pending_turns,
    mark_pending_turn_attempt,
    register_memory_store,
    rotate_active_thread,
    save_pending_turn,
)
from server.app.agent_memory.schemas import DEFAULT_MEMORY_STORE_ID, default_memory_store


@pytest.mark.unit
async def test_list_memory_stores_discovers_keyword_metadata():
    created = datetime.now(timezone.utc)
    rows = [(DEFAULT_MEMORY_STORE_ID, "Default memory", "Persistent", "KEYWORD", None, None, None, None, created)]
    with patch(
        "server.app.agent_memory.repository.execute_sql",
        new_callable=AsyncMock,
        return_value=rows,
    ):
        stores = await list_memory_stores(MagicMock())

    assert len(stores) == 1
    assert stores[0].search_strategy == "keyword"
    assert stores[0].embedding_model is None


@pytest.mark.unit
async def test_register_memory_store_inserts_then_reads_immutable_contract():
    store = default_memory_store()
    row = (
        store.memory_store_id,
        store.alias,
        store.description,
        "KEYWORD",
        None,
        None,
        None,
        None,
        store.created_at,
    )
    conn = AsyncMock()
    with patch(
        "server.app.agent_memory.repository.execute_sql",
        new_callable=AsyncMock,
        side_effect=[None, [row]],
    ) as execute:
        persisted = await register_memory_store(conn, store)

    assert persisted == store
    assert execute.await_count == 2
    conn.commit.assert_awaited_once_with()


@pytest.mark.unit
async def test_get_or_create_active_thread_returns_database_winner():
    user_id = uuid4()
    created = datetime.now(timezone.utc)
    row = (user_id.bytes, DEFAULT_MEMORY_STORE_ID, "winner", 1, created, created)
    conn = AsyncMock()
    with patch(
        "server.app.agent_memory.repository.execute_sql",
        new_callable=AsyncMock,
        side_effect=[None, [row]],
    ):
        thread = await get_or_create_active_thread(conn, user_id, DEFAULT_MEMORY_STORE_ID)

    assert thread.thread_id == "winner"
    assert thread.version == 1
    conn.commit.assert_awaited_once_with()


@pytest.mark.unit
async def test_last_active_memory_store_uses_most_recent_pointer():
    user_id = uuid4()
    with patch(
        "server.app.agent_memory.repository.execute_sql",
        new_callable=AsyncMock,
        return_value=[("AIO_MEMORY_REC",)],
    ) as execute:
        store_id = await get_last_active_memory_store(MagicMock(), user_id)

    assert store_id == "AIO_MEMORY_REC"
    execute.assert_awaited_once()
    call = execute.await_args
    assert call is not None
    assert "ORDER BY updated DESC" in call.args[1]
    assert call.args[2] == {"user_id": user_id.bytes}


@pytest.mark.unit
async def test_rotate_active_thread_rejects_stale_version_before_update():
    user_id = uuid4()
    created = datetime.now(timezone.utc)
    row = (user_id.bytes, DEFAULT_MEMORY_STORE_ID, "current", 3, created, created)
    conn = AsyncMock()
    with (
        patch(
            "server.app.agent_memory.repository.execute_sql",
            new_callable=AsyncMock,
            return_value=[row],
        ) as execute,
        pytest.raises(ActiveThreadConflictError, match="retry"),
    ):
        await rotate_active_thread(conn, user_id, DEFAULT_MEMORY_STORE_ID, expected_version=2)

    execute.assert_awaited_once()
    conn.rollback.assert_awaited_once_with()


@pytest.mark.unit
@pytest.mark.parametrize(("rows", "available"), [([("TRUE",)], True), ([("FALSE",)], False), ([], False)])
async def test_retention_readiness_reports_managed_purge_job(rows, available):
    with patch(
        "server.app.agent_memory.repository.execute_sql",
        new_callable=AsyncMock,
        return_value=rows,
    ):
        readiness = await inspect_retention_readiness(MagicMock())

    assert readiness.logical_expiry_available is True
    assert readiness.physical_purge_available is available


@pytest.mark.unit
async def test_storage_usage_reports_only_aggregate_segment_metrics():
    with patch(
        "server.app.agent_memory.repository.execute_sql",
        new_callable=AsyncMock,
        return_value=[(7, 16384)],
    ) as execute:
        usage = await inspect_memory_storage_usage(MagicMock())

    assert usage.segment_count == 7
    assert usage.bytes_allocated == 16384
    assert execute.await_args is not None
    assert "user_segments" in execute.await_args.args[1]


@pytest.mark.unit
async def test_pending_turn_round_trip_uses_authenticated_owner_and_json_metadata():
    turn = PendingMemoryTurn(
        turn_id=uuid4(),
        user_id=uuid4(),
        memory_store_id=DEFAULT_MEMORY_STORE_ID,
        thread_id="thread-1",
        user_content="question",
        assistant_content="answer",
        history_enabled=True,
        assistant_metadata={"memory_degraded": False},
    )
    row = (
        turn.turn_id.bytes,
        turn.user_id.bytes,
        turn.memory_store_id,
        turn.thread_id,
        {
            "user_content": turn.user_content,
            "assistant_content": turn.assistant_content,
            "history_enabled": True,
            "assistant_metadata": turn.assistant_metadata,
        },
        2,
    )
    conn = AsyncMock()
    with patch(
        "server.app.agent_memory.repository.execute_sql",
        new_callable=AsyncMock,
        side_effect=[None, [row], None, None],
    ) as execute:
        await save_pending_turn(conn, turn)
        loaded = await list_pending_turns(conn, turn.user_id, turn.memory_store_id)
        await mark_pending_turn_attempt(conn, turn.turn_id)
        await delete_pending_turn(conn, turn.turn_id)

    assert loaded == [PendingMemoryTurn(**{**turn.__dict__, "attempts": 2})]
    assert execute.await_args_list[0].kwargs["input_sizes"]["payload"] == oracledb.DB_TYPE_JSON
    assert execute.await_args_list[1].args[2]["user_id"] == turn.user_id.bytes
    assert conn.commit.await_count == 3
