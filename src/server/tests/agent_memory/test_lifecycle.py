"""Tests for Agent Memory managed-schema and client lifecycle."""

import asyncio
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import oracledb
import pytest
from oracleagentmemory.apis.ttl import TimeToLiveAnchor
from pydantic import SecretStr

from server.app.agent_memory.lifecycle import (
    AgentMemoryLifecycle,
    MemoryStoreRuntimeState,
    _construct_client,
    build_memory_embedder,
    close_agent_memory,
    get_agent_memory_lifecycle,
    initialize_agent_memory,
)
from server.app.agent_memory.repository import (
    ActiveThreadConflictError,
    MemoryStorageUsage,
    RetentionReadiness,
    get_or_create_active_thread,
    inspect_memory_storage_usage,
    inspect_retention_readiness,
    rotate_active_thread,
)
from server.app.agent_memory.schemas import (
    DEFAULT_MEMORY_STORE_ID,
    MemoryEmbeddingModel,
    MemoryStoreConfig,
    default_memory_store,
)
from server.app.database.config import close_pool
from server.app.database.registry import init_core_database
from server.app.database.schemas import DatabaseConfig
from server.app.database.sql import execute_sql
from server.app.models.schemas import ModelConfig
from server.tests.conftest import make_core_db_config


def _make_async_pool(conn):
    pool = MagicMock()
    pool.acquire.return_value.__aenter__ = AsyncMock(return_value=conn)
    pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)
    return pool


@pytest.mark.unit
def test_keyword_client_construction_uses_explicit_strategy_and_policy():
    pool = MagicMock()
    with patch("server.app.agent_memory.lifecycle.OracleAgentMemory") as client_class:
        _construct_client(pool, default_memory_store(), MagicMock(name="policy"), None)

    kwargs = client_class.call_args.kwargs
    assert kwargs["connection"] is pool
    assert kwargs["memory_store_id"] == DEFAULT_MEMORY_STORE_ID
    assert kwargs["embedder"] is None
    assert kwargs["search_strategy"].value == "keyword"
    assert kwargs["memory_extraction_config"].extract_memories is False
    assert kwargs["memory_extraction_config"].memory_extraction_token_limit == 8192


@pytest.mark.unit
def test_embedder_uses_recorded_model_dimension_and_resolved_secret():
    model = ModelConfig(
        type="embed",
        provider="openai",
        id="text-embedding-3-small",
        enabled=True,
        status="available",
        api_base="https://example.test/v1",
        api_key=SecretStr("secret"),
    )
    with patch("server.app.agent_memory.lifecycle.Embedder") as embedder_class:
        build_memory_embedder(model, 1536, [])

    embedder_class.assert_called_once_with(
        model="openai/text-embedding-3-small",
        api_base="https://example.test/v1",
        api_key="secret",
        embedding_dimension=1536,
        max_input_tokens=8192,
        trust_env=True,
    )


@pytest.mark.unit
async def test_start_creates_default_store_before_persisting_metadata():
    conn = MagicMock()
    lifecycle = AgentMemoryLifecycle(_make_async_pool(conn), MagicMock())
    runtime_client = MagicMock()
    prepare = AsyncMock(return_value=runtime_client)
    lifecycle._prepare_store = prepare
    default = default_memory_store()

    with (
        patch("server.app.agent_memory.lifecycle.list_memory_stores", new_callable=AsyncMock, return_value=[]),
        patch(
            "server.app.agent_memory.lifecycle.register_memory_store",
            new_callable=AsyncMock,
            return_value=default,
        ) as register,
        patch(
            "server.app.agent_memory.lifecycle.inspect_retention_readiness",
            new_callable=AsyncMock,
            return_value=RetentionReadiness(True, False),
        ),
        patch(
            "server.app.agent_memory.lifecycle.inspect_memory_storage_usage",
            new_callable=AsyncMock,
            return_value=MemoryStorageUsage(4, 8192),
        ),
    ):
        await lifecycle.start([], [])

    prepare.assert_awaited_once()
    assert prepare.await_args is not None
    prepared_store = prepare.await_args.args[0]
    assert prepared_store.memory_store_id == DEFAULT_MEMORY_STORE_ID
    register.assert_awaited_once_with(conn, prepared_store)
    assert lifecycle.get_client(DEFAULT_MEMORY_STORE_ID) is runtime_client
    assert lifecycle.stores == (MemoryStoreRuntimeState(default, True),)


@pytest.mark.unit
async def test_unprotected_store_reuses_sdk_upgrade_client_at_runtime():
    pool = MagicMock()
    lifecycle = AgentMemoryLifecycle(MagicMock(), pool)
    administrative = MagicMock()
    administrative.close_async = AsyncMock()
    with patch("server.app.agent_memory.lifecycle._construct_client", return_value=administrative) as construct:
        assert await lifecycle._prepare_store(default_memory_store(), [], []) is administrative

    assert construct.call_args.args[2].name == "CREATE_IF_NECESSARY"
    administrative.close_async.assert_not_awaited()


@pytest.mark.unit
async def test_protected_store_closes_administrative_client_before_protection():
    pool = MagicMock()
    lifecycle = AgentMemoryLifecycle(MagicMock(), pool, owner="APP_OWNER", security=MagicMock())
    administrative = MagicMock()
    administrative.close_async = AsyncMock()

    with (
        patch("server.app.agent_memory.lifecycle._construct_client", return_value=administrative) as construct,
        patch("server.app.agent_memory.lifecycle._protect_store") as protect,
    ):
        assert await lifecycle._prepare_store(default_memory_store(), [], []) is None

    assert construct.call_args.args[2].name == "CREATE_IF_NECESSARY"
    administrative.close_async.assert_awaited_once_with(timeout=30.0)
    protect.assert_called_once_with(pool, "APP_OWNER", DEFAULT_MEMORY_STORE_ID)


@pytest.mark.unit
async def test_end_user_grant_retries_failures_and_caches_success_per_store():
    pool = MagicMock()
    lifecycle = AgentMemoryLifecycle(MagicMock(), pool, owner="APP_OWNER", security=MagicMock())
    lifecycle._accepting = True
    user_id = uuid4()

    with patch(
        "server.app.agent_memory.lifecycle._grant_end_user", side_effect=[RuntimeError("unavailable"), None, None]
    ) as grant:
        with pytest.raises(RuntimeError, match="unavailable"):
            await lifecycle.ensure_end_user(user_id, DEFAULT_MEMORY_STORE_ID)
        await lifecycle.ensure_end_user(user_id, DEFAULT_MEMORY_STORE_ID)
        await lifecycle.ensure_end_user(user_id, DEFAULT_MEMORY_STORE_ID)
        await lifecycle.ensure_end_user(user_id, "SECOND_STORE")

    assert [call.args for call in grant.call_args_list] == [
        (pool, "APP_OWNER", DEFAULT_MEMORY_STORE_ID, user_id),
        (pool, "APP_OWNER", DEFAULT_MEMORY_STORE_ID, user_id),
        (pool, "APP_OWNER", "SECOND_STORE", user_id),
    ]


@pytest.mark.unit
async def test_initialize_and_close_own_dedicated_sync_pool():
    core = DatabaseConfig(alias="CORE")
    core.pool = MagicMock()
    sync_pool = MagicMock()

    with (
        patch("server.app.agent_memory.lifecycle.create_sync_pool", return_value=sync_pool),
        patch.object(AgentMemoryLifecycle, "start", new_callable=AsyncMock),
        patch.object(AgentMemoryLifecycle, "close", new_callable=AsyncMock) as close,
    ):
        lifecycle = await initialize_agent_memory(core, [], [])
        assert get_agent_memory_lifecycle() is lifecycle
        await close_agent_memory()

    close.assert_awaited_once_with()
    with pytest.raises(RuntimeError, match="not initialized"):
        get_agent_memory_lifecycle()


@pytest.mark.unit
async def test_create_store_persists_only_after_managed_schema_initialization():
    conn = MagicMock()
    lifecycle = AgentMemoryLifecycle(_make_async_pool(conn), MagicMock())
    lifecycle._accepting = True
    store = MemoryStoreConfig(alias="Experiment")
    client = MagicMock()
    lifecycle._prepare_store = AsyncMock(return_value=client)

    with patch(
        "server.app.agent_memory.lifecycle.register_memory_store",
        new_callable=AsyncMock,
        return_value=store,
    ) as register:
        state = await lifecycle.create_store(store, [], [])

    lifecycle._prepare_store.assert_awaited_once_with(store, [], [])
    register.assert_awaited_once_with(conn, store)
    assert state == MemoryStoreRuntimeState(store, True)
    assert lifecycle.get_client(store.memory_store_id) is client


@pytest.mark.unit
async def test_create_store_drops_managed_schema_when_metadata_registration_fails():
    conn = MagicMock()
    memory_pool = MagicMock()
    lifecycle = AgentMemoryLifecycle(_make_async_pool(conn), memory_pool)
    lifecycle._accepting = True
    store = MemoryStoreConfig(alias="Conflicting experiment")
    client = MagicMock()
    client.close_async = AsyncMock()
    lifecycle._prepare_store = AsyncMock(return_value=client)

    with (
        patch(
            "server.app.agent_memory.lifecycle.register_memory_store",
            new_callable=AsyncMock,
            side_effect=RuntimeError("metadata unavailable"),
        ),
        patch("server.app.agent_memory.lifecycle._drop_memory_store") as drop,
        pytest.raises(RuntimeError, match="metadata unavailable"),
    ):
        await lifecycle.create_store(store, [], [])

    client.close_async.assert_awaited_once_with(timeout=30.0)
    drop.assert_called_once_with(memory_pool, store.memory_store_id)


@pytest.mark.unit
async def test_unavailable_vector_store_can_open_for_deletion_without_its_model_configuration():
    lifecycle = AgentMemoryLifecycle(MagicMock(), MagicMock())
    lifecycle._accepting = True
    store = MemoryStoreConfig(
        alias="Unavailable semantic store",
        embedding_model=MemoryEmbeddingModel(provider="openai", id="disabled-embed"),
        embedding_dimension=1536,
    )
    lifecycle._states[store.memory_store_id] = MemoryStoreRuntimeState(store, False, "Model disabled")
    client = MagicMock()
    client.close_async = AsyncMock()

    deletion_embedder = object()
    with (
        patch("server.app.agent_memory.lifecycle.Embedder", return_value=deletion_embedder) as embedder,
        patch("server.app.agent_memory.lifecycle._construct_client", return_value=client) as construct,
    ):
        async with lifecycle.deletion_client(store.memory_store_id) as opened:
            assert opened is client

    deletion_store = construct.call_args.args[1]
    assert deletion_store == store
    assert construct.call_args.args[2].name == "REQUIRE_EXISTING"
    assert construct.call_args.args[3] is deletion_embedder
    embedder.assert_called_once_with(
        model="openai/disabled-embed",
        embedding_dimension=1536,
        max_input_tokens=8192,
        trust_env=True,
    )
    client.close_async.assert_awaited_once()


@pytest.mark.unit
async def test_close_stops_accepting_and_closes_clients_before_pool():
    lifecycle = AgentMemoryLifecycle(MagicMock(), MagicMock())
    client = MagicMock()
    client.close_async = AsyncMock()
    lifecycle._clients[DEFAULT_MEMORY_STORE_ID] = client
    lifecycle._accepting = True

    await lifecycle.close()

    client.close_async.assert_awaited_once()
    cast(Any, lifecycle._memory_pool.close).assert_called_once_with(True)
    with pytest.raises(RuntimeError, match="not accepting"):
        lifecycle.get_client(DEFAULT_MEMORY_STORE_ID)


@pytest.mark.integration
@pytest.mark.db
async def test_existing_store_upgrades_to_current_sdk_contract_and_remains_shared(configure_db_env):
    """The SDK reopens existing data at its current schema contract without a pinned version."""
    del configure_db_env
    core = make_core_db_config()
    lifecycle = None
    user_id = uuid4()
    sdk_user_id = f"integration-{uuid4()}"
    phrase = f"persistent keyword {uuid4()}"
    vector_models = [
        ModelConfig(
            type="embed",
            provider="ollama",
            id="memory-embed-one",
            api_base="http://localhost:11434",
            enabled=True,
            status="available",
        ),
        ModelConfig(
            type="embed",
            provider="ollama",
            id="memory-embed-two",
            api_base="http://localhost:11434",
            enabled=True,
            status="available",
        ),
    ]
    try:
        await init_core_database(core)
        assert core.pool is not None
        core_pool = core.pool
        lifecycle = await initialize_agent_memory(core, [], [])
        client = lifecycle.get_client(DEFAULT_MEMORY_STORE_ID)
        await client.add_memory_async(
            phrase,
            user_id=sdk_user_id,
            agent_id="AI_OPTIMIZER",
        )
        vector_one = MemoryStoreConfig(
            memory_store_id="AIO_MEMORY_V1",
            alias="Vector one",
            embedding_model=MemoryEmbeddingModel(provider="ollama", id="memory-embed-one"),
            embedding_dimension=8,
        )
        vector_two = MemoryStoreConfig(
            memory_store_id="AIO_MEMORY_V2",
            alias="Vector two",
            embedding_model=MemoryEmbeddingModel(provider="ollama", id="memory-embed-two"),
            embedding_dimension=16,
        )
        await lifecycle.create_store(vector_one, vector_models, [])
        await lifecycle.create_store(vector_two, vector_models, [])

        async with core_pool.acquire() as conn:
            rows = await execute_sql(
                conn,
                "SELECT search_strategy, embedding_model_id FROM aio_memory_stores "
                "WHERE memory_store_id = :memory_store_id",
                {"memory_store_id": DEFAULT_MEMORY_STORE_ID},
            )
            assert rows == [("KEYWORD", None)]
            vector_rows = await execute_sql(
                conn,
                "SELECT memory_store_id, embedding_model_id, embedding_dimension "
                "FROM aio_memory_stores WHERE memory_store_id IN ('AIO_MEMORY_V1', 'AIO_MEMORY_V2') "
                "ORDER BY memory_store_id",
            )
            assert vector_rows == [
                ("AIO_MEMORY_V1", "memory-embed-one", 8),
                ("AIO_MEMORY_V2", "memory-embed-two", 16),
            ]
            await execute_sql(
                conn,
                "INSERT INTO aio_users (user_id, username, auth_source, database_username, role) "
                "VALUES (:user_id, :username, 'DATABASE_END_USER', :database_username, 'MEMBER')",
                {
                    "user_id": user_id.bytes,
                    "username": f"memory-{user_id}",
                    "database_username": f"M{user_id.hex[:20]}".upper(),
                },
            )
            await conn.commit()

        async def resolve_pointer():
            async with core_pool.acquire() as conn:
                return await get_or_create_active_thread(conn, user_id, DEFAULT_MEMORY_STORE_ID)

        first, second = await asyncio.gather(resolve_pointer(), resolve_pointer())
        assert first == second

        async def rotate_pointer():
            async with core_pool.acquire() as conn:
                return await rotate_active_thread(
                    conn,
                    user_id,
                    DEFAULT_MEMORY_STORE_ID,
                    expected_version=first.version,
                )

        rotations = await asyncio.gather(
            rotate_pointer(),
            rotate_pointer(),
            return_exceptions=True,
        )
        assert sum(not isinstance(result, Exception) for result in rotations) == 1
        assert sum(isinstance(result, ActiveThreadConflictError) for result in rotations) == 1

        await close_agent_memory()
        lifecycle = await initialize_agent_memory(core, vector_models, [])
        reopened = lifecycle.get_client(DEFAULT_MEMORY_STORE_ID)
        lifecycle.get_client("AIO_MEMORY_V1")
        lifecycle.get_client("AIO_MEMORY_V2")
        async with core_pool.acquire() as conn:
            # Compare the persisted store with the SDK's reported contract instead
            # of pinning a release-specific schema version in this test.
            schema_versions = await execute_sql(
                conn,
                "SELECT "
                "JSON_VALUE(oam_agent_memory_store.describe_memory_store(:memory_store_id), '$.schema_version'), "
                "JSON_VALUE(oam_agent_memory_store.get_package_info(), '$.schema_version') "
                "FROM dual",
                {"memory_store_id": DEFAULT_MEMORY_STORE_ID},
                max_rows=1,
            )
        assert schema_versions is not None
        assert len(schema_versions) == 1
        registered_schema_version, sdk_schema_version = schema_versions[0]
        assert sdk_schema_version
        assert registered_schema_version == sdk_schema_version
        results = await reopened.search_async(
            phrase,
            user_id=sdk_user_id,
            agent_id="AI_OPTIMIZER",
            exact_user_match=True,
            exact_agent_match=True,
            record_types=["memory"],
            max_results=5,
        )
        assert any(result.content == phrase for result in results)
    finally:
        await close_agent_memory()
        await close_pool(core.pool)


@pytest.mark.integration
@pytest.mark.db
async def test_real_store_filters_expired_records_and_managed_job_purges_them(configure_db_env):
    """Logical expiry is immediate and the enabled managed job removes the physical row."""
    del configure_db_env
    core = make_core_db_config()
    memory_user_id = f"retention-{uuid4()}"
    expired_memory_id = str(uuid4())
    live_memory_id = str(uuid4())
    expired_phrase = f"expired retention phrase {uuid4()}"
    live_phrase = f"live retention phrase {uuid4()}"
    lifecycle = None
    try:
        await init_core_database(core)
        assert core.pool is not None
        lifecycle = await initialize_agent_memory(core, [], [])
        client = lifecycle.get_client(DEFAULT_MEMORY_STORE_ID)

        await client.add_memory_async(
            live_phrase,
            memory_id=live_memory_id,
            user_id=memory_user_id,
            agent_id="AI_OPTIMIZER",
        )
        await client.add_memory_async(
            expired_phrase,
            memory_id=expired_memory_id,
            user_id=memory_user_id,
            agent_id="AI_OPTIMIZER",
            timestamp=(datetime.now(timezone.utc) - timedelta(days=3)).isoformat(),
            ttl_days=1,
            ttl_anchor=TimeToLiveAnchor.TIMESTAMP,
        )

        live_results = await client.search_async(
            live_phrase,
            user_id=memory_user_id,
            agent_id="AI_OPTIMIZER",
            exact_user_match=True,
            exact_agent_match=True,
            record_types=["memory"],
            max_results=5,
        )
        expired_results = await client.search_async(
            expired_phrase,
            user_id=memory_user_id,
            agent_id="AI_OPTIMIZER",
            exact_user_match=True,
            exact_agent_match=True,
            record_types=["memory"],
            max_results=5,
        )
        assert any(result.id == live_memory_id for result in live_results)
        assert all(result.id != expired_memory_id for result in expired_results)

        async with core.pool.acquire() as conn:
            readiness = await inspect_retention_readiness(conn)
            usage = await inspect_memory_storage_usage(conn)
            assert readiness.logical_expiry_available is True
            assert readiness.physical_purge_available is True
            assert usage.segment_count > 0
            assert usage.bytes_allocated > 0
            application_only_usage = await execute_sql(
                conn,
                "SELECT COUNT(DISTINCT segment_name), COALESCE(SUM(bytes), 0) FROM user_segments "
                "WHERE SUBSTR(segment_name, 1, 11) = 'AIO_MEMORY_' "
                "OR SUBSTR(segment_name, 1, 13) = 'AGENT_MEMORY_'",
                max_rows=1,
            )
            assert application_only_usage is not None
            assert usage.segment_count > int(application_only_usage[0][0])
            assert usage.bytes_allocated > int(application_only_usage[0][1])

            memory_table_rows = await execute_sql(
                conn,
                "SELECT table_name FROM user_tab_columns GROUP BY table_name HAVING "
                "COUNT(DISTINCT CASE WHEN column_name IN ('RECORD_ID', 'MEMORY_TYPE', 'EXPIRES_AT') "
                "THEN column_name END) = 3",
            )
            assert memory_table_rows is not None
            matching_tables = []
            for (table_name,) in memory_table_rows:
                candidate = oracledb.enquote_name(str(table_name))
                matches = await execute_sql(
                    conn,
                    f"SELECT COUNT(*) FROM {candidate} WHERE record_id IN (:live_memory_id, :expired_memory_id)",
                    {"live_memory_id": live_memory_id, "expired_memory_id": expired_memory_id},
                    max_rows=1,
                )
                if matches == [(2,)]:
                    matching_tables.append(candidate)
            assert len(matching_tables) == 1
            memory_table = matching_tables[0]
            expiration_rows = await execute_sql(
                conn,
                f"SELECT record_id, expires_at FROM {memory_table} "
                "WHERE record_id IN (:live_memory_id, :expired_memory_id) ORDER BY record_id",
                {"live_memory_id": live_memory_id, "expired_memory_id": expired_memory_id},
            )
            assert expiration_rows is not None
            expirations = {record_id: expires_at for record_id, expires_at in expiration_rows}
            assert expirations[live_memory_id] is None
            assert expirations[expired_memory_id] is not None

            job_rows = await execute_sql(
                conn,
                "SELECT job_name, enabled FROM user_scheduler_jobs "
                "WHERE comments = 'OracleAgentMemory expired-record purge'",
                max_rows=100,
            )
            assert job_rows is not None
            assert job_rows
            assert all(enabled == "TRUE" for _, enabled in job_rows)
            for job_name, _ in job_rows:
                await execute_sql(
                    conn,
                    "BEGIN DBMS_SCHEDULER.RUN_JOB(job_name => :job_name, use_current_session => TRUE); END;",
                    {"job_name": job_name},
                    ignored_error_codes=frozenset(),
                )
            remaining = await execute_sql(
                conn,
                f"SELECT COUNT(*) FROM {memory_table} WHERE record_id = :record_id",
                {"record_id": expired_memory_id},
                max_rows=1,
            )
            assert remaining == [(0,)]
    finally:
        if lifecycle is not None:
            with suppress(Exception):
                await lifecycle.get_client(DEFAULT_MEMORY_STORE_ID).delete_user_async(memory_user_id, cascade=True)
        await close_agent_memory()
        await close_pool(core.pool)
