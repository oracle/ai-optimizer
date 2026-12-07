"""Tests for Agent Memory CORE repositories."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from server.app.agent_memory.repository import (
    ActiveThreadConflictError,
    get_or_create_active_thread,
    inspect_retention_readiness,
    list_memory_stores,
    register_memory_store,
    rotate_active_thread,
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
