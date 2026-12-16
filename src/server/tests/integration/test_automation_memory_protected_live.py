"""Opt-in protected Agent Memory worker isolation against a dedicated OCI test deployment."""

import os
from uuid import uuid4

import oracledb
import pytest

from server.app.agent_memory.lifecycle import close_agent_memory, initialize_agent_memory
from server.app.agent_memory.repository import delete_user_memory_state
from server.app.agent_memory.schemas import DEFAULT_MEMORY_STORE_ID, MemoryStoreConfig
from server.app.agent_memory.service import get_agent_memory_service
from server.app.core.settings import require_core_database_config, settings
from server.app.database.config import close_pool
from server.app.database.registry import init_core_database
from server.app.database.sql import execute_sql


@pytest.mark.integration
@pytest.mark.db
async def test_protected_worker_memory_isolated_across_users_and_stores():
    if os.environ.get("AIO_TEST_PROTECTED_MEMORY") != "1":
        pytest.skip("Requires a dedicated OCI IAM-protected Agent Memory test deployment")
    core = require_core_database_config()
    await init_core_database(core)
    assert core.pool is not None
    users = [uuid4(), uuid4()]
    lifecycle = None
    second_store = None
    scopes = []
    try:
        async with core.pool.acquire() as conn:
            for user_id in users:
                await execute_sql(
                    conn,
                    "INSERT INTO aio_users (user_id, username, auth_source, issuer, subject, role, status) "
                    "VALUES (:user_id, :username, 'OIDC', :issuer, :subject, 'MEMBER', 'ACTIVE')",
                    {
                        "user_id": user_id.bytes,
                        "username": f"automation-test-{user_id}",
                        "issuer": "automation-test",
                        "subject": str(user_id),
                    },
                    ignored_error_codes=frozenset(),
                )
            await conn.commit()
        lifecycle = await initialize_agent_memory(core, settings.model_configs, settings.oci_configs)
        assert lifecycle.security is not None, "Protected runtime credentials are required"
        second_store = await lifecycle.create_store(MemoryStoreConfig(alias=f"Automation test {uuid4()}"), [], [])
        service = get_agent_memory_service()
        first = await service.resolve_job_scope(users[0], DEFAULT_MEMORY_STORE_ID)
        second_user = await service.resolve_job_scope(users[1], DEFAULT_MEMORY_STORE_ID)
        second_store_scope = await service.resolve_job_scope(users[0], second_store.config.memory_store_id)
        scopes.extend((first, second_user, second_store_scope))
        for scope, marker in zip(scopes, ("first-user", "second-user", "second-store"), strict=True):
            await service.append_completed_turn(
                scope, turn_id=uuid4(), user_content=f"{marker} question", assistant_content=f"{marker} answer"
            )
        for scope, marker in zip(scopes, ("first-user", "second-user", "second-store"), strict=True):
            contents = [item.content for item in await service.load_visible_history(scope)]
            assert contents == [f"{marker} question", f"{marker} answer"]
        async with service._operation(first):
            client = await service._client(first)
            try:
                other_thread = await client.get_thread_async(second_user.active_thread.thread_id)
            except (KeyError, PermissionError, oracledb.DatabaseError):
                other_thread = None
            assert other_thread is None
    finally:
        if lifecycle is not None:
            service = get_agent_memory_service()
            for scope in scopes:
                async with service._operation(scope):
                    client = await service._client(scope)
                    await client.delete_user_async(scope.memory_user_id, cascade=True)
            if second_store is not None:
                await lifecycle.delete_store(second_store.config.memory_store_id)
            await close_agent_memory()
        async with core.pool.acquire() as conn:
            for user_id in users:
                await delete_user_memory_state(conn, user_id)
                await execute_sql(conn, "DELETE FROM aio_users WHERE user_id = :id", {"id": user_id.bytes})
            await conn.commit()
        await close_pool(core.pool)
