"""Tests for the authenticated Agent Memory application adapter."""

import asyncio
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import oracledb
import pytest
from starlette.requests import Request

from server.app.agent_memory.lifecycle import (
    AgentMemoryLifecycle,
    MemoryStoreRuntimeState,
    close_agent_memory,
    initialize_agent_memory,
)
from server.app.agent_memory.models import MemoryStoreModelUnavailableError
from server.app.agent_memory.repository import (
    ActiveMemoryThread,
    MemoryStoreMetadataConflictError,
    PendingMemoryTurn,
)
from server.app.agent_memory.schemas import (
    DEFAULT_MEMORY_STORE_ID,
    MAX_MEMORY_MESSAGE_CHARS,
    MAX_RECENT_MEMORY_MESSAGES,
    MemoryStoreConfig,
    default_memory_store,
)
from server.app.agent_memory.security import memory_end_user_name
from server.app.agent_memory.service import (
    AGENT_ID,
    AgentMemoryConfigurationError,
    AgentMemoryConflictError,
    AgentMemoryConversationNotFoundError,
    AgentMemoryDeletionError,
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
from server.app.database.config import close_pool, create_sync_pool
from server.app.database.registry import init_core_database
from server.app.database.schemas import DatabaseConfig
from server.app.database.sql import execute_sql
from server.app.models.schemas import ModelConfig, ModelIdentity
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
async def test_completed_turn_rejects_oversized_content_before_sdk_work():
    context = _auth_context()
    client = MagicMock()
    service = AgentMemoryService(_lifecycle(MagicMock(), client))
    scope = MemoryScope.create(
        user_id=context.principal.user_id,
        memory_store_id=DEFAULT_MEMORY_STORE_ID,
        active_thread=_active_thread(context.principal.user_id),
        seal=service._scope_seal,
        end_user_security_context=None,
    )

    with pytest.raises(AgentMemoryConfigurationError, match="supported size"):
        await service.append_completed_turn(
            scope,
            turn_id=uuid4(),
            user_content="x" * (MAX_MEMORY_MESSAGE_CHARS + 1),
            assistant_content="answer",
        )

    client.get_thread_async.assert_not_called()


@pytest.mark.unit
async def test_store_listing_marks_last_available_store_as_preferred():
    context = _auth_context()
    lifecycle = _lifecycle(MagicMock(), MagicMock())
    service = AgentMemoryService(lifecycle)
    with patch(
        "server.app.agent_memory.service.get_last_active_memory_store",
        new_callable=AsyncMock,
        return_value=DEFAULT_MEMORY_STORE_ID,
    ):
        stores = await service.list_stores(context)

    assert len(stores) == 1
    assert stores[0].memory_store_id == DEFAULT_MEMORY_STORE_ID
    assert stores[0].preferred is True


@pytest.mark.unit
async def test_admin_store_creation_derives_dimension_from_selected_available_model(monkeypatch):
    context = _auth_context(admin=True)
    lifecycle = _lifecycle(MagicMock(), MagicMock())
    lifecycle.create_store = AsyncMock(
        side_effect=lambda store, _models, _profiles: MemoryStoreRuntimeState(store, True)
    )
    embeddings = MagicMock()
    embeddings.aembed_query = AsyncMock(return_value=[0.1, 0.2, 0.3])
    model = ModelConfig(
        type="embed",
        provider="openai",
        id="embed",
        enabled=True,
        status="available",
    )
    monkeypatch.setattr(settings, "model_configs", [model])
    monkeypatch.setattr("server.app.agent_memory.service.get_client_embed", MagicMock(return_value=embeddings))
    service = AgentMemoryService(lifecycle)

    result = await service.create_store(
        context,
        alias="Semantic memory",
        embedding_model=ModelIdentity(provider="openai", id="embed"),
    )

    assert result.config.embedding_dimension == 3
    assert result.config.embedding_model is not None
    assert (result.config.embedding_model.provider, result.config.embedding_model.id) == ("openai", "embed")
    lifecycle.create_store.assert_awaited_once()


@pytest.mark.unit
async def test_admin_store_creation_reports_alias_conflict(monkeypatch):
    context = _auth_context(admin=True)
    lifecycle = _lifecycle(MagicMock(), MagicMock())
    lifecycle.create_store = AsyncMock(side_effect=MemoryStoreMetadataConflictError())
    embeddings = MagicMock()
    embeddings.aembed_query = AsyncMock(return_value=[0.1, 0.2])
    monkeypatch.setattr(
        settings,
        "model_configs",
        [ModelConfig(type="embed", provider="openai", id="embed", enabled=True, status="available")],
    )
    monkeypatch.setattr("server.app.agent_memory.service.get_client_embed", MagicMock(return_value=embeddings))
    service = AgentMemoryService(lifecycle)

    with pytest.raises(AgentMemoryConflictError, match="name"):
        await service.create_store(
            context,
            alias="Existing memory",
            embedding_model=ModelIdentity(provider="openai", id="embed"),
        )


@pytest.mark.unit
async def test_admin_store_creation_reports_embedding_probe_failure(monkeypatch, caplog):
    context = _auth_context(admin=True)
    lifecycle = _lifecycle(MagicMock(), MagicMock())
    embeddings = MagicMock()
    embeddings.aembed_query = AsyncMock(side_effect=RuntimeError("provider failed"))
    monkeypatch.setattr(
        settings,
        "model_configs",
        [ModelConfig(type="embed", provider="openai", id="embed", enabled=True, status="available")],
    )
    monkeypatch.setattr("server.app.agent_memory.service.get_client_embed", MagicMock(return_value=embeddings))
    service = AgentMemoryService(lifecycle)

    with pytest.raises(AgentMemoryConfigurationError, match="could not generate embeddings"):
        await service.create_store(
            context,
            alias="Semantic memory",
            embedding_model=ModelIdentity(provider="openai", id="embed"),
        )

    assert "provider failed" in caplog.text
    lifecycle.create_store.assert_not_called()


@pytest.mark.unit
async def test_admin_store_creation_reports_unavailable_store_model(monkeypatch):
    context = _auth_context(admin=True)
    lifecycle = _lifecycle(MagicMock(), MagicMock())
    lifecycle.create_store = AsyncMock(side_effect=MemoryStoreModelUnavailableError("Vector support is unavailable"))
    embeddings = MagicMock()
    embeddings.aembed_query = AsyncMock(return_value=[0.1, 0.2])
    monkeypatch.setattr(
        settings,
        "model_configs",
        [ModelConfig(type="embed", provider="openai", id="embed", enabled=True, status="available")],
    )
    monkeypatch.setattr("server.app.agent_memory.service.get_client_embed", MagicMock(return_value=embeddings))
    service = AgentMemoryService(lifecycle)

    with pytest.raises(AgentMemoryConfigurationError, match="Vector support is unavailable"):
        await service.create_store(
            context,
            alias="Semantic memory",
            embedding_model=ModelIdentity(provider="openai", id="embed"),
        )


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
    with (
        patch(
            "server.app.agent_memory.service.get_or_create_active_thread", new_callable=AsyncMock, return_value=active
        ) as resolve,
        patch("server.app.agent_memory.service.lock_active_thread", new_callable=AsyncMock),
    ):
        scope = await service.resolve_scope(context)

    resolve.assert_awaited_once_with(conn, context.principal.user_id, DEFAULT_MEMORY_STORE_ID)
    lifecycle.ensure_end_user.assert_awaited_once_with(context.principal.user_id, DEFAULT_MEMORY_STORE_ID)
    client.create_thread_async.assert_awaited_once_with(thread_id=active.thread_id, user_id=username, agent_id=AGENT_ID)
    lifecycle.get_client.assert_not_called()
    assert scope.memory_user_id == username
    assert not in_operation


@pytest.mark.unit
async def test_protected_job_scope_uses_database_identity_without_bearer(monkeypatch):
    from server.app.agent_memory.security import MemorySecurityContextResolver

    user_id = uuid4()
    name = memory_end_user_name(user_id)
    conn = MagicMock()
    client = MagicMock()
    client.get_thread_async = AsyncMock(return_value=SimpleNamespace(user_id=name, agent_id=AGENT_ID))
    lifecycle = _lifecycle(conn, client)
    lifecycle.ensure_end_user = AsyncMock()
    lifecycle.get_request_client = AsyncMock(return_value=client)
    security_context = object()
    resolver = MagicMock(spec=MemorySecurityContextResolver)
    resolver.for_user = AsyncMock(return_value=security_context)

    @asynccontextmanager
    async def operation(payload):
        assert payload is security_context
        yield

    monkeypatch.setattr("server.app.agent_memory.service.OracleMemoryEndUserSecurityContext", operation)
    service = AgentMemoryService(lifecycle, own_row_policy_enabled=True, security_context_resolver=resolver)
    with patch(
        "server.app.agent_memory.service.get_or_create_active_thread",
        new_callable=AsyncMock,
        return_value=_active_thread(user_id),
    ):
        scope = await service.resolve_job_scope(user_id, DEFAULT_MEMORY_STORE_ID)
    assert scope.user_id == user_id
    assert scope.memory_user_id == name
    resolver.for_user.assert_awaited_once_with(user_id)
    lifecycle.ensure_end_user.assert_awaited_once_with(user_id, DEFAULT_MEMORY_STORE_ID)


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
async def test_retry_pending_turn_uses_original_identity_and_deterministic_id():
    context = _auth_context()
    lifecycle = _lifecycle(MagicMock(), MagicMock())
    service = AgentMemoryService(lifecycle)
    scope = MemoryScope.create(
        user_id=context.principal.user_id,
        memory_store_id=DEFAULT_MEMORY_STORE_ID,
        active_thread=_active_thread(context.principal.user_id, thread_id="current-thread"),
        seal=service._scope_seal,
        end_user_security_context=None,
    )
    pending = PendingMemoryTurn(
        turn_id=uuid4(),
        user_id=context.principal.user_id,
        memory_store_id=DEFAULT_MEMORY_STORE_ID,
        thread_id="original-thread",
        user_content="question",
        assistant_content="answer",
        history_enabled=True,
        assistant_metadata={"memory_degraded": False},
    )

    with (
        patch("server.app.agent_memory.service.list_pending_turns", AsyncMock(return_value=[pending])),
        patch("server.app.agent_memory.service.delete_pending_turn", new_callable=AsyncMock) as delete,
        patch.object(service, "append_completed_turn", new_callable=AsyncMock) as append,
    ):
        assert await service.retry_pending_turns(scope) == 1

    assert append.await_args is not None
    retry_scope = append.await_args.args[0]
    assert retry_scope.user_id == scope.user_id
    assert retry_scope.active_thread.thread_id == "original-thread"
    assert append.await_args.kwargs["turn_id"] == pending.turn_id
    delete.assert_awaited_once()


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
        raise TimeoutError("The write completed before its acknowledgement")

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
    thread.get_messages_async.assert_awaited_once_with(limit=None)


@pytest.mark.unit
async def test_load_recent_history_requests_only_the_model_replay_window():
    context = _auth_context()
    thread = SimpleNamespace(
        user_id=str(context.principal.user_id),
        agent_id=AGENT_ID,
        get_messages_async=AsyncMock(return_value=[]),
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

    assert await service.load_recent_history(scope) == ()

    thread.get_messages_async.assert_awaited_once_with(limit=MAX_RECENT_MEMORY_MESSAGES)


@pytest.mark.unit
async def test_failed_conversation_delete_does_not_rotate_active_thread():
    context = _auth_context()
    client = MagicMock()
    client.get_thread_async = AsyncMock(
        return_value=SimpleNamespace(user_id=str(context.principal.user_id), agent_id=AGENT_ID)
    )
    client.wait_for_memory_extraction_async = AsyncMock()
    client.delete_thread_async = AsyncMock(side_effect=TimeoutError)
    service = AgentMemoryService(_lifecycle(MagicMock(), client))
    scope = MemoryScope.create(
        user_id=context.principal.user_id,
        memory_store_id=DEFAULT_MEMORY_STORE_ID,
        active_thread=_active_thread(context.principal.user_id),
        seal=service._scope_seal,
        end_user_security_context=None,
    )
    with (
        patch("server.app.agent_memory.service.lock_active_thread", new_callable=AsyncMock),
        patch("server.app.agent_memory.service.rotate_active_thread", new_callable=AsyncMock) as rotate,
        pytest.raises(AgentMemoryDeletionError),
    ):
        await service.delete_thread(scope)

    client.delete_thread_async.assert_awaited_once_with(scope.active_thread.thread_id)
    rotate.assert_not_awaited()


@pytest.mark.unit
async def test_user_delete_timeout_preserves_application_memory_state():
    context = _auth_context()
    client = MagicMock()
    client.wait_for_memory_extraction_async = AsyncMock()
    client.delete_user_async = AsyncMock(side_effect=TimeoutError)
    lifecycle = _lifecycle(MagicMock(), client)

    @asynccontextmanager
    async def deletion_client(_store_id):
        yield client

    lifecycle.deletion_client = deletion_client
    service = AgentMemoryService(lifecycle)
    scope = MemoryScope.create(
        user_id=context.principal.user_id,
        memory_store_id=DEFAULT_MEMORY_STORE_ID,
        active_thread=_active_thread(context.principal.user_id),
        seal=service._scope_seal,
        end_user_security_context=None,
    )
    with (
        patch("server.app.agent_memory.service.lock_user_memory_state", new_callable=AsyncMock),
        patch("server.app.agent_memory.service.delete_user_memory_state", new_callable=AsyncMock) as delete_state,
        pytest.raises(AgentMemoryDeletionError),
    ):
        await service.delete_user_data(scope)

    client.delete_user_async.assert_awaited_once_with(str(context.principal.user_id), cascade=True)
    delete_state.assert_not_awaited()


async def _verify_durable_chat_history(
    lifecycle: AgentMemoryLifecycle,
    service: AgentMemoryService,
    replica: AgentMemoryService,
    context: AuthContext,
    store_id: str,
) -> None:
    scope = await service.resolve_scope(context)
    other_scope = await replica.resolve_scope(context)
    empty_history = await service.load_recent_history(scope)
    assert empty_history == ()
    assert await replica.load_recent_history(other_scope) == ()
    turn_id = uuid4()
    turn = {
        "turn_id": turn_id,
        "user_content": "Disabled history question",
        "assistant_content": "Disabled history reply",
        "history_enabled": False,
        "assistant_metadata": {"token_usage": {"total_tokens": 10}},
        "history": empty_history,
    }

    first_ids = await service.append_completed_turn(scope, **turn)
    assert await replica.append_completed_turn(other_scope, **turn) == first_ids
    durable_history = await replica.load_recent_history(other_scope)
    assert [message.id for message in durable_history] == list(first_ids)
    assert [message.history_enabled for message in durable_history] == [False, False]
    assert durable_history[-1].metadata["token_usage"] == {"total_tokens": 10}

    queued_turn_id = uuid4()
    await service.queue_pending_turn(
        scope,
        turn_id=queued_turn_id,
        user_content="Queued question",
        assistant_content="Queued reply",
        history_enabled=True,
        assistant_metadata={"memory_degraded": False},
    )
    assert await replica.retry_pending_turns(other_scope) == 1
    durable_history = await service.load_recent_history(scope)
    assert [message.content for message in durable_history[-2:]] == ["Queued question", "Queued reply"]
    with pytest.raises(AgentMemoryConflictError):
        await replica.append_completed_turn(other_scope, **{**turn, "turn_id": uuid4()})

    cross_thread_memory = f"cross-thread memory {uuid4()}"
    await lifecycle.get_client(DEFAULT_MEMORY_STORE_ID).add_memory_async(
        cross_thread_memory,
        user_id=str(context.principal.user_id),
        agent_id=AGENT_ID,
        thread_id=scope.active_thread.thread_id,
    )

    selected_scope = await replica.resolve_scope(context, store_id)
    selected_scope = await replica.rotate_thread(selected_scope)
    await replica.append_completed_turn(
        selected_scope,
        turn_id=uuid4(),
        user_content="Other store",
        assistant_content="Separate reply",
        history=(),
    )
    assert await service.load_visible_history(scope) == durable_history
    assert [message.content for message in await replica.load_visible_history(selected_scope)] == [
        "Other store",
        "Separate reply",
    ]
    isolated_context = await replica.build_bounded_context(selected_scope, cross_thread_memory)
    assert cross_thread_memory not in isolated_context.content

    rotated = await replica.rotate_thread(other_scope)
    assert (await service.resolve_scope(context)).active_thread == rotated.active_thread
    assert await replica.load_visible_history(rotated) == ()
    remembered_context = await replica.build_bounded_context(rotated, cross_thread_memory)
    assert cross_thread_memory in remembered_context.content
    assert remembered_context.metadata == {"untrusted": True, "source": "agent_memory"}
    with pytest.raises(AgentMemoryConflictError):
        await service.append_completed_turn(scope, **{**turn, "turn_id": uuid4(), "history": durable_history})

    thread_id = UUID(scope.active_thread.thread_id)
    await replica.set_conversation_title(rotated, thread_id, "My database chat")
    await replica.set_conversation_title(rotated, thread_id, "Generated title", only_if_untitled=True)
    listed = {
        conversation.thread_id: conversation
        for conversation in await replica.list_conversations(context, DEFAULT_MEMORY_STORE_ID)
    }
    assert listed[thread_id].title == "My database chat"
    assert listed[thread_id].created_at is not None

    resumed = await replica.resume_thread(rotated, thread_id)
    current = await service.resolve_scope(context)
    assert current.active_thread == resumed.active_thread
    assert resumed.active_thread.version > scope.active_thread.version
    assert await service.load_visible_history(current) == durable_history
    with pytest.raises(AgentMemoryConflictError):
        await service.append_completed_turn(scope, **{**turn, "turn_id": uuid4(), "history": durable_history})
    await replica.rotate_thread(resumed)


async def _verify_on_second_lifecycle(
    core: DatabaseConfig,
    lifecycle: AgentMemoryLifecycle,
    service: AgentMemoryService,
    context: AuthContext,
) -> None:
    new_store = await lifecycle.create_store(MemoryStoreConfig(alias=f"Chat {uuid4()}"), [], [])
    replica_pool = await asyncio.to_thread(create_sync_pool, core)
    replica = AgentMemoryLifecycle(lifecycle.metadata_pool, replica_pool)
    try:
        await replica.start([], [])
        replica_service = AgentMemoryService(replica)
        first_worker = await service.resolve_job_scope(context.principal.user_id, new_store.config.memory_store_id)
        other_worker = await replica_service.resolve_job_scope(
            context.principal.user_id, new_store.config.memory_store_id
        )
        assert first_worker.memory_user_id == other_worker.memory_user_id
        assert first_worker.active_thread.thread_id == other_worker.active_thread.thread_id
        await _verify_durable_chat_history(
            lifecycle,
            service,
            replica_service,
            context,
            new_store.config.memory_store_id,
        )
    finally:
        await replica.close()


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
        await _verify_on_second_lifecycle(core, lifecycle, service, first_context)
        first_scope = await service.resolve_scope(first_context)
        second_scope = await service.resolve_scope(second_context)
        first_job_scope = await service.resolve_job_scope(first_context.principal.user_id, DEFAULT_MEMORY_STORE_ID)
        second_job_scope = await service.resolve_job_scope(second_context.principal.user_id, DEFAULT_MEMORY_STORE_ID)
        assert first_job_scope.user_id == first_scope.user_id
        assert first_job_scope.memory_user_id != second_job_scope.memory_user_id
        assert first_job_scope.active_thread.thread_id != second_job_scope.active_thread.thread_id
        other_store = await lifecycle.create_store(MemoryStoreConfig(alias=f"Worker {uuid4()}"), [], [])
        try:
            from server.app.automation.memory import append_result, load_context
            from server.app.automation.schemas import AgentMemoryBinding

            other_scope = await service.resolve_job_scope(
                first_context.principal.user_id, other_store.config.memory_store_id
            )
            binding = (AgentMemoryBinding(memory_store_id=other_store.config.memory_store_id, access="read_write"),)
            step_id = uuid4()
            await append_result(
                first_context.principal.user_id,
                step_id,
                binding,
                {"question": "other store private question"},
                {"answer": "other store private answer"},
            )
            await append_result(
                first_context.principal.user_id,
                step_id,
                binding,
                {"question": "other store private question"},
                {"answer": "other store private answer"},
            )
            assert "other store private" not in await load_context(
                second_context.principal.user_id, binding, "question"
            )
            assert [message.content for message in await service.load_visible_history(first_job_scope)] == []
            assert await service.load_visible_history(other_scope) == ()
            written_scope = await service.resolve_job_scope(
                first_context.principal.user_id, other_store.config.memory_store_id, step_id=step_id
            )
            assert len(await service.load_visible_history(written_scope)) == 2
        finally:
            await lifecycle.delete_store(other_store.config.memory_store_id)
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

        first_thread_id = UUID(first_scope.active_thread.thread_id)
        assert first_thread_id not in {
            item.thread_id for item in await service.list_conversations(second_context, DEFAULT_MEMORY_STORE_ID)
        }
        with pytest.raises(AgentMemoryConversationNotFoundError):
            await service.resume_thread(second_scope, first_thread_id)
        with pytest.raises(AgentMemoryConversationNotFoundError):
            await service.set_conversation_title(second_scope, first_thread_id, "Other user's chat")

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

        deleted_thread_id = UUID(first_scope.active_thread.thread_id)
        first_scope = await service.delete_thread(first_scope)
        assert (await service.resolve_scope(first_context)).active_thread == first_scope.active_thread
        assert await service.load_visible_history(first_scope) == ()
        assert deleted_thread_id not in {
            item.thread_id for item in await service.list_conversations(first_context, DEFAULT_MEMORY_STORE_ID)
        }
        with pytest.raises(AgentMemoryConversationNotFoundError):
            await service.resume_thread(first_scope, deleted_thread_id)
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
