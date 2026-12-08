"""Tests for the authenticated Agent Memory application adapter."""

from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import oracledb
import pytest
from starlette.requests import Request

from server.app.agent_memory.lifecycle import (
    MemoryStoreRuntimeState,
    close_agent_memory,
    initialize_agent_memory,
)
from server.app.agent_memory.repository import ActiveMemoryThread
from server.app.agent_memory.schemas import DEFAULT_MEMORY_STORE_ID, default_memory_store
from server.app.agent_memory.security import memory_end_user_name
from server.app.agent_memory.service import (
    AGENT_ID,
    AgentMemoryForbiddenError,
    AgentMemoryService,
    MemoryScope,
    get_agent_memory_service,
)
from server.app.auth import local, users
from server.app.auth.models import AuthContext, Principal, RequestCredential
from server.app.auth.provisioning import install_provisioning_package
from server.app.auth.service import AUTHENTICATORS, request_auth_context
from server.app.auth.setup import _ensure_connect_role, _ensure_login_data_role
from server.app.core.settings import settings
from server.app.database.config import close_pool
from server.app.database.registry import init_core_database
from server.app.database.sql import execute_sql
from server.tests.conftest import make_core_db_config


def _auth_context(*, admin: bool = False) -> AuthContext:
    user_id = uuid4()
    return AuthContext(
        principal=Principal(
            user_id=user_id,
            subject=f"subject-{user_id}",
            username=f"user-{user_id}",
            auth_source="oidc",
            roles=frozenset({"admin" if admin else "member"}),
        ),
        credential=RequestCredential(kind="bearer", value="verified-token"),
        workspace_key=f"user:{user_id}",
    )


def _active_thread(user_id, *, thread_id: str = "thread-1", version: int = 1) -> ActiveMemoryThread:
    now = datetime.now(timezone.utc)
    return ActiveMemoryThread(user_id, DEFAULT_MEMORY_STORE_ID, thread_id, version, now, now)


def _lifecycle(conn, client):
    pool = MagicMock()
    pool.acquire.return_value.__aenter__ = AsyncMock(return_value=conn)
    pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)
    lifecycle = MagicMock()
    lifecycle.metadata_pool = pool
    lifecycle.stores = (MemoryStoreRuntimeState(default_memory_store(), True),)
    lifecycle.get_client.return_value = client
    return lifecycle


@pytest.mark.unit
async def test_resolve_scope_uses_only_verified_principal_identity():
    context = _auth_context()
    conn = MagicMock()
    thread = SimpleNamespace(
        user_id=str(context.principal.user_id),
        agent_id=AGENT_ID,
        thread_id="thread-1",
    )
    client = MagicMock()
    client.get_thread_async = AsyncMock(return_value=thread)
    service = AgentMemoryService(_lifecycle(conn, client))
    active = _active_thread(context.principal.user_id)

    with patch(
        "server.app.agent_memory.service.get_or_create_active_thread",
        new_callable=AsyncMock,
        return_value=active,
    ) as resolve:
        scope = await service.resolve_scope(context)

    resolve.assert_awaited_once_with(conn, context.principal.user_id, DEFAULT_MEMORY_STORE_ID)
    assert scope.user_id == context.principal.user_id
    assert scope.agent_id == AGENT_ID
    assert scope.active_thread == active
    with pytest.raises(TypeError):
        MemoryScope()


@pytest.mark.unit
async def test_scope_from_another_service_is_rejected():
    context = _auth_context()
    client = MagicMock()
    first = AgentMemoryService(_lifecycle(MagicMock(), client))
    second = AgentMemoryService(_lifecycle(MagicMock(), client))
    scope = MemoryScope.create(
        user_id=context.principal.user_id,
        memory_store_id=DEFAULT_MEMORY_STORE_ID,
        active_thread=_active_thread(context.principal.user_id),
        seal=first._scope_seal,
        end_user_security_context=None,
    )

    with pytest.raises(AgentMemoryForbiddenError, match="scope"):
        await second.load_visible_history(scope)


@pytest.mark.unit
async def test_own_row_policy_fails_closed_without_database_context():
    context = _auth_context()
    service = AgentMemoryService(
        _lifecycle(MagicMock(), MagicMock()),
        own_row_policy_enabled=True,
    )

    with pytest.raises(AgentMemoryForbiddenError, match="security context"):
        await service.resolve_scope(context)


@pytest.mark.unit
async def test_protected_scope_uses_passwordless_database_user_for_sdk_rows(monkeypatch):
    context = _auth_context()
    username = memory_end_user_name(context.principal.user_id)
    conn = MagicMock()
    thread = SimpleNamespace(user_id=username, agent_id=AGENT_ID)
    client = MagicMock()
    client.get_thread_async = AsyncMock(side_effect=KeyError)
    client.create_thread_async = AsyncMock(return_value=thread)
    lifecycle = _lifecycle(conn, client)
    lifecycle.ensure_end_user = AsyncMock()
    token_context = object()
    in_operation = False

    @asynccontextmanager
    async def operation(payload):
        nonlocal in_operation
        assert payload is token_context
        in_operation = True
        try:
            yield
        finally:
            in_operation = False

    async def get_request_client(_store_id):
        assert in_operation
        return client

    lifecycle.get_request_client = AsyncMock(side_effect=get_request_client)
    monkeypatch.setattr("server.app.agent_memory.service.OracleMemoryEndUserSecurityContext", operation)
    service = AgentMemoryService(
        lifecycle, own_row_policy_enabled=True, security_context_resolver=AsyncMock(return_value=token_context)
    )
    active = _active_thread(context.principal.user_id)
    with patch(
        "server.app.agent_memory.service.get_or_create_active_thread", new_callable=AsyncMock, return_value=active
    ) as resolve:
        scope = await service.resolve_scope(context)

    resolve.assert_awaited_once_with(conn, context.principal.user_id, DEFAULT_MEMORY_STORE_ID)
    lifecycle.ensure_end_user.assert_awaited_once_with(context.principal.user_id, DEFAULT_MEMORY_STORE_ID)
    client.create_thread_async.assert_awaited_once_with(thread_id=active.thread_id, user_id=username, agent_id=AGENT_ID)
    lifecycle.get_client.assert_not_called()
    assert scope.memory_user_id == username
    assert not in_operation


@pytest.mark.unit
async def test_bounded_context_uses_exact_user_and_agent_scope():
    context = _auth_context()
    result = SimpleNamespace(
        id="memory-1",
        content="Prefers concise answers",
        record=SimpleNamespace(record_type="preference"),
        status=SimpleNamespace(value="valid"),
    )
    client = MagicMock()
    client.search_async = AsyncMock(return_value=[result])
    service = AgentMemoryService(_lifecycle(MagicMock(), client))
    scope = MemoryScope.create(
        user_id=context.principal.user_id,
        memory_store_id=DEFAULT_MEMORY_STORE_ID,
        active_thread=_active_thread(context.principal.user_id),
        seal=service._scope_seal,
        end_user_security_context=None,
    )

    memory_context = await service.build_bounded_context(scope, "How should I answer?")

    client.search_async.assert_awaited_once_with(
        "How should I answer?",
        user_id=str(context.principal.user_id),
        agent_id=AGENT_ID,
        thread_id=None,
        exact_user_match=True,
        exact_agent_match=True,
        exact_thread_match=False,
        record_types=["memory", "guideline", "fact", "preference"],
        max_results=5,
        token_budget=2000,
        include_invalid_results=False,
    )
    assert "<relevant_information>" in memory_context.content
    assert "Prefers concise answers" in memory_context.content
    assert memory_context.metadata == {"untrusted": True, "source": "agent_memory"}


@pytest.mark.unit
async def test_append_completed_turn_is_deterministic_and_idempotent():
    context = _auth_context()
    stored = []

    async def get_message(message_id):
        for message in stored:
            if message.id == message_id:
                return message
        raise KeyError(message_id)

    thread = SimpleNamespace(
        user_id=str(context.principal.user_id),
        agent_id=AGENT_ID,
        get_message_async=AsyncMock(side_effect=get_message),
    )

    async def add_messages(messages):
        stored.extend(messages)
        return [message.id for message in messages]

    thread.add_messages_async = AsyncMock(side_effect=add_messages)
    client = MagicMock()
    client.get_thread_async = AsyncMock(return_value=thread)
    service = AgentMemoryService(_lifecycle(MagicMock(), client))
    scope = MemoryScope.create(
        user_id=context.principal.user_id,
        memory_store_id=DEFAULT_MEMORY_STORE_ID,
        active_thread=_active_thread(context.principal.user_id),
        seal=service._scope_seal,
        end_user_security_context=None,
    )
    turn_id = uuid4()

    first = await service.append_completed_turn(
        scope,
        turn_id=turn_id,
        user_content="Question",
        assistant_content="Answer",
    )
    second = await service.append_completed_turn(
        scope,
        turn_id=turn_id,
        user_content="Question",
        assistant_content="Answer",
    )

    assert first == second
    assert len(set(first)) == 2
    assert [(message.role, message.content) for message in stored] == [
        ("user", "Question"),
        ("assistant", "Answer"),
    ]
    thread.add_messages_async.assert_awaited_once()


@pytest.mark.unit
async def test_load_visible_history_normalizes_sdk_messages():
    context = _auth_context()
    messages = [
        SimpleNamespace(id="1", role="user", content="Question", timestamp="2026-12-07T12:00:00Z"),
        SimpleNamespace(id="2", role="assistant", content="Answer", timestamp="2026-12-07T12:00:01Z"),
    ]
    thread = SimpleNamespace(
        user_id=str(context.principal.user_id),
        agent_id=AGENT_ID,
        get_messages_async=AsyncMock(return_value=messages),
    )
    client = MagicMock()
    client.get_thread_async = AsyncMock(return_value=thread)
    service = AgentMemoryService(_lifecycle(MagicMock(), client))
    scope = MemoryScope.create(
        user_id=context.principal.user_id,
        memory_store_id=DEFAULT_MEMORY_STORE_ID,
        active_thread=_active_thread(context.principal.user_id),
        seal=service._scope_seal,
        end_user_security_context=None,
    )

    history = await service.load_visible_history(scope)

    assert [(message.role, message.content) for message in history] == [
        ("user", "Question"),
        ("assistant", "Answer"),
    ]
    assert history[0].timestamp is not None


@pytest.mark.integration
@pytest.mark.db
async def test_real_store_keeps_authenticated_users_isolated(configure_db_env, monkeypatch):
    """Local database sign-ins can use the default store under their verified scope."""
    del configure_db_env
    core = make_core_db_config()
    usernames = [f"M{uuid4().hex[:20].upper()}" for _ in range(2)]
    password = f"Memory_{uuid4().hex[:16]}_7"
    contexts = []
    lifecycle = None
    try:
        await init_core_database(core)
        assert core.pool is not None
        monkeypatch.setattr(settings, "database_configs", [core])
        monkeypatch.setitem(AUTHENTICATORS, "local_users", local.DatabaseSessionAuthenticator())
        async with core.pool.acquire() as conn:
            await _ensure_connect_role(conn)
            await _ensure_login_data_role(conn, "AIO_LOGIN_ROLE")
            await install_provisioning_package(conn)
        for username in usernames:
            member = await users.create_member(username, password, None, None)
            issued, _ = await local.login_database_user(username, password)
            request = Request({"type": "http", "headers": [(b"authorization", f"Bearer {issued.token}".encode())]})
            context = await request_auth_context(request)
            assert context.principal.auth_source == "database_end_user"
            assert context.principal.user_id == member.user_id
            contexts.append(context)

        lifecycle = await initialize_agent_memory(core, [], [])
        service = get_agent_memory_service()
        first_context, second_context = contexts
        first_scope = await service.resolve_scope(first_context)
        second_scope = await service.resolve_scope(second_context)
        await service.append_completed_turn(
            first_scope,
            turn_id=uuid4(),
            user_content="first user's question",
            assistant_content="first user's answer",
        )
        await service.append_completed_turn(
            second_scope,
            turn_id=uuid4(),
            user_content="second user's question",
            assistant_content="second user's answer",
        )

        first_history = await service.load_visible_history(first_scope)
        second_history = await service.load_visible_history(second_scope)
        assert [message.content for message in first_history] == [
            "first user's question",
            "first user's answer",
        ]
        assert [message.content for message in second_history] == [
            "second user's question",
            "second user's answer",
        ]
        assert first_scope.active_thread.thread_id != second_scope.active_thread.thread_id

        client = lifecycle.get_client(DEFAULT_MEMORY_STORE_ID)
        await client.add_memory_async(
            "first user's private preference",
            user_id=str(first_context.principal.user_id),
            agent_id=AGENT_ID,
        )
        await client.add_memory_async(
            "second user's private preference",
            user_id=str(second_context.principal.user_id),
            agent_id=AGENT_ID,
        )
        first_memory = await service.build_bounded_context(first_scope, "private preference")
        assert "first user's private preference" in first_memory.content
        assert "second user's private preference" not in first_memory.content

        first_scope = await service.delete_thread(first_scope)
        assert await service.load_visible_history(first_scope) == ()
        assert [message.content for message in await service.load_visible_history(second_scope)] == [
            "second user's question",
            "second user's answer",
        ]

        await service.delete_user_data(first_scope)
        assert [message.content for message in await service.load_visible_history(second_scope)] == [
            "second user's question",
            "second user's answer",
        ]
        async with core.pool.acquire() as conn:
            first_pointers = await execute_sql(
                conn,
                "SELECT thread_id FROM aio_memory_active_threads WHERE user_id = :user_id",
                {"user_id": first_context.principal.user_id.bytes},
            )
        assert first_pointers == []
    finally:
        if lifecycle is not None:
            service = AgentMemoryService(lifecycle)
            for context in contexts:
                try:
                    scope = await service.resolve_scope(context)
                    await service.delete_user_data(scope)
                except Exception:
                    pass
        if core.pool is not None:
            async with core.pool.acquire() as conn:
                for username in usernames:
                    await execute_sql(
                        conn,
                        "DELETE FROM aio_users WHERE database_username = :username",
                        {"username": username},
                    )
                    with suppress(oracledb.DatabaseError):
                        await execute_sql(conn, f'DROP END USER "{username}"', ignored_error_codes=frozenset())
                await conn.commit()
        await close_agent_memory()
        await close_pool(core.pool)
