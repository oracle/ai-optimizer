"""
Tests for the /v1/chat/streams endpoint.
"""
# spell-checker: disable

import asyncio
import json
from types import SimpleNamespace
from typing import Any, AsyncGenerator, Dict, List
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest

from server.app.agent_memory.lifecycle import MemoryStoreRuntimeState
from server.app.agent_memory.schemas import (
    DEFAULT_MEMORY_STORE_ID,
    MAX_MEMORY_MESSAGE_CHARS,
    MemoryContext,
    MemoryEmbeddingModel,
    MemoryMessage,
    MemoryStoreConfig,
    MemoryStoreSummary,
    SavedConversation,
    default_memory_store,
)
from server.app.agent_memory.service import (
    AgentMemoryConflictError,
    AgentMemoryForbiddenError,
    AgentMemoryUnavailableError,
)
from server.app.api.v1.endpoints import chat as chat_endpoint
from server.app.core.settings import _client_store, settings
from server.tests.conftest import make_test_model_config
from server.tests.constants import TEST_OLLAMA_MODEL_ID
from server.tests.runtime.shared_helpers import ollama_available


@pytest.mark.unit
def test_chat_request_rejects_oversized_persisted_message():
    with pytest.raises(ValueError, match="at most"):
        chat_endpoint.ChatRequest.model_validate(
            {"messages": [{"role": "user", "content": "x" * (MAX_MEMORY_MESSAGE_CHARS + 1)}]}
        )


@pytest.fixture
def memory_service(monkeypatch):
    scope = SimpleNamespace(
        active_thread=SimpleNamespace(thread_id=str(uuid4())),
        memory_store_id=DEFAULT_MEMORY_STORE_ID,
    )
    service = SimpleNamespace(
        resolve_scope=AsyncMock(return_value=scope),
        load_recent_history=AsyncMock(return_value=()),
        retry_pending_turns=AsyncMock(return_value=0),
        build_bounded_context=AsyncMock(
            side_effect=lambda _scope, _query, messages: MemoryContext(content="", recent_messages=messages)
        ),
        load_visible_history=AsyncMock(return_value=()),
        append_completed_turn=AsyncMock(),
        queue_pending_turn=AsyncMock(),
        clear_pending_turn=AsyncMock(),
        rotate_thread=AsyncMock(return_value=scope),
        list_conversations=AsyncMock(return_value=[]),
        resume_thread=AsyncMock(return_value=scope),
        set_conversation_title=AsyncMock(),
        delete_thread=AsyncMock(),
        delete_user_data=AsyncMock(),
        list_stores=AsyncMock(
            return_value=(
                MemoryStoreSummary(
                    **default_memory_store().model_dump(),
                    available=True,
                ),
            )
        ),
        create_store=AsyncMock(),
    )
    monkeypatch.setattr(chat_endpoint, "get_agent_memory_service", lambda: service)
    return service


async def _collect_sse(response) -> List[str]:
    """Collect 'data:' payloads from an SSE StreamingResponse."""
    payloads: List[str] = []
    async for line in response.aiter_lines():
        if not line:
            continue
        line = line.strip()  # noqa: PLW2901
        if not line.startswith("data:"):
            continue
        payload = line[len("data:") :].strip()
        payloads.append(payload)
        if payload == "[DONE]":
            break
    return payloads


def _loads(payload: str) -> Dict[str, Any]:
    """Decode a JSON payload, asserting success."""
    return json.loads(payload)


def test_internal_mcp_url_uses_https_loopback_for_wildcard_bind():
    """Wildcard bind addresses should become dialable loopback targets."""
    assert (
        chat_endpoint._internal_mcp_url(
            server_address="0.0.0.0",
            server_port=8000,
            server_url_prefix="",
        )
        == "https://127.0.0.1:8000/mcp/"
    )


def test_internal_mcp_url_preserves_url_prefix():
    """Mounted deployments should call MCP below the configured prefix."""
    assert (
        chat_endpoint._internal_mcp_url(
            server_address="localhost",
            server_port=9443,
            server_url_prefix="optimizer/",
        )
        == "https://localhost:9443/optimizer/mcp/"
    )


@pytest.mark.unit
@pytest.mark.anyio
async def test_streams_happy_path(app_client, auth_headers, monkeypatch, memory_service):
    """Aggregates streamed chunks into completion payload with metadata."""

    async def fake_stream(*_args, **_kwargs) -> AsyncGenerator[Dict[str, Any], None]:
        yield {"type": "heartbeat"}
        yield {"type": "stream", "content": "Hello"}
        yield {"type": "stream", "content": " world"}
        yield {
            "type": "_meta",
            "route": "llm_only",
            "result": "Hello world",
            "persistable": True,
            "vs_metadata": {"documents": [{"page_content": "docs"}]},
            "sql_metadata": {"executed_sql": ["SELECT * FROM drivers"]},
        }
        yield {
            "type": "_token_usage",
            "prompt_tokens": 12,
            "completion_tokens": 8,
            "total_tokens": 20,
        }

    monkeypatch.setattr(
        chat_endpoint,
        "_orchestrator",
        AsyncMock(execute_chat_stream=fake_stream),
    )

    resp = await app_client.post(
        "/v1/chat/streams",
        json={"messages": [{"role": "user", "content": "Say hello"}]},
        headers=auth_headers,
    )

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert ": keep-alive\n\n" in resp.text

    payloads = await _collect_sse(resp)
    assert payloads[-1] == "[DONE]"

    parsed = [_loads(p) for p in payloads[:-1]]
    stream_chunks = [p for p in parsed if p["type"] == "stream"]
    completion = next(p for p in parsed if p["type"] == "completion")

    assert [c["content"] for c in stream_chunks] == ["Hello", " world"]
    assert completion["content"] == "Hello world"
    assert completion["route"] == "llm_only"
    assert completion["vs_metadata"] == {"documents": [{"page_content": "docs"}]}
    assert completion["sql_metadata"] == {"executed_sql": ["SELECT * FROM drivers"]}
    assert completion["token_usage"] == {
        "prompt_tokens": 12,
        "completion_tokens": 8,
        "total_tokens": 20,
    }

    assert completion["persisted"] is True
    assert memory_service.append_completed_turn.await_args.kwargs["assistant_content"] == "Hello world"


@pytest.mark.unit
@pytest.mark.anyio
async def test_streams_status_and_error_passthrough(app_client, auth_headers, monkeypatch, memory_service):
    """Status and error events stream through without completion payload."""

    async def fake_stream(*_args, **_kwargs):
        yield {"type": "status", "content": "Thinking"}
        yield {"type": "error", "content": "Failed to answer."}

    monkeypatch.setattr(
        chat_endpoint,
        "_orchestrator",
        AsyncMock(execute_chat_stream=fake_stream),
    )

    resp = await app_client.post(
        "/v1/chat/streams",
        json={"messages": [{"role": "user", "content": "break it"}]},
        headers=auth_headers,
    )

    payloads = await _collect_sse(resp)
    assert payloads[-1] == "[DONE]"

    parsed = [_loads(p) for p in payloads[:-1]]

    assert parsed == [
        {"type": "status", "content": "Thinking"},
        {"type": "error", "content": "Failed to answer."},
    ]

    memory_service.append_completed_turn.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.anyio
async def test_streams_exception_translated_to_error_event(app_client, auth_headers, monkeypatch, memory_service):
    """Unexpected orchestrator errors are converted to error events and completion stops."""

    async def failing_stream(*_args, **_kwargs):
        raise RuntimeError("boom")
        yield  # pragma: no cover

    monkeypatch.setattr(
        chat_endpoint,
        "_orchestrator",
        AsyncMock(execute_chat_stream=failing_stream),
    )

    resp = await app_client.post(
        "/v1/chat/streams",
        json={"messages": [{"role": "user", "content": "trigger failure"}]},
        headers=auth_headers,
    )

    payloads = await _collect_sse(resp)
    assert payloads[-1] == "[DONE]"

    error_payloads = [_loads(p) for p in payloads[:-1]]
    assert len(error_payloads) == 1
    assert error_payloads[0]["type"] == "error"
    assert "boom" in error_payloads[0]["content"]


@pytest.mark.integration
@pytest.mark.anyio
@pytest.mark.skipif(not ollama_available(), reason="ollama not running at 127.0.0.1:11434")
async def test_streams_ollama_integration(app_client, auth_headers, memory_service):
    """Streams a short prompt end-to-end against a running Ollama instance.

    Verifies real token-by-token streaming reaches the SSE consumer:

    - More than one ``stream`` chunk arrives (the no-stream fallback in
      ``session.execute`` would emit a single chunk of the whole answer; that
      shape would have masked an ``include_types`` regression on
      ``astream_events``).
    - The ``completion`` event matches the assembled chunk content.
    - The ``completion`` event carries non-zero ``token_usage``, exercising
      the ``UsageMetadataCallbackHandler`` path end-to-end (the endpoint
      folds the internal ``_token_usage`` event into ``completion``).
    - No ``error`` events.
    """
    original_settings = settings.client_settings
    original_store = dict(_client_store)
    original_models = list(settings.model_configs)

    try:
        new_settings = original_settings.model_copy(deep=True)
        new_settings.ll_model.provider = "ollama"
        new_settings.ll_model.id = TEST_OLLAMA_MODEL_ID
        new_settings.tools_enabled = []
        settings.client_settings = new_settings
        _client_store.clear()
        settings.model_configs = [
            make_test_model_config(
                provider="ollama",
                id=TEST_OLLAMA_MODEL_ID,
                type="ll",
                api_base="http://127.0.0.1:11434",
                enabled=True,
                usable=True,
            ),
        ]

        resp = await app_client.post(
            "/v1/chat/streams",
            json={"messages": [{"role": "user", "content": "Count from 1 to 5, one number per line."}]},
            headers=auth_headers,
        )
        assert resp.status_code == 200

        payloads = await _collect_sse(resp)
        assert payloads[-1] == "[DONE]"

        parsed = [_loads(p) for p in payloads[:-1]]
        stream_chunks = [p for p in parsed if p["type"] == "stream"]
        error_events = [p for p in parsed if p["type"] == "error"]
        completion = next((p for p in parsed if p["type"] == "completion"), None)

        assert not error_events, f"Unexpected error events: {error_events}"
        assert stream_chunks, "Expected on_chat_model_stream chunks — streaming not engaged"
        assert len(stream_chunks) > 1, (
            f"Expected multiple incremental stream chunks (real token streaming); "
            f"got {len(stream_chunks)} — the no-stream fallback in session.execute likely fired, "
            f"which means astream_events delivered no on_chat_model_stream events"
        )
        assert completion is not None, "Expected a completion event"
        assembled = "".join(chunk["content"] for chunk in stream_chunks)
        assert assembled.strip()
        assert completion["content"].strip() == assembled.strip()
        token_usage = completion.get("token_usage")
        assert token_usage, (
            "Expected token_usage on the completion event — UsageMetadataCallbackHandler should observe usage"
        )
        assert token_usage.get("total_tokens", 0) > 0, f"Expected non-zero total_tokens, got {token_usage}"
        assert completion["persisted"] is True
        memory_service.set_conversation_title.assert_awaited_once()
        assert memory_service.set_conversation_title.await_args.args[2].strip()
    finally:
        settings.client_settings = original_settings
        _client_store.clear()
        _client_store.update(original_store)
        settings.model_configs = original_models


@pytest.mark.unit
async def test_durable_completion_replays_only_eligible_recent_messages(
    app_client, auth_headers, monkeypatch, memory_service
):
    memory_service.load_recent_history.return_value = (
        MemoryMessage(role="user", content="earlier question", history_enabled=False),
        MemoryMessage(role="assistant", content="earlier reply", history_enabled=False),
        MemoryMessage(role="user", content="replayable question"),
        MemoryMessage(role="assistant", content="replayable reply"),
    )
    engine = AsyncMock(return_value={"result": "Answer", "persistable": True})
    monkeypatch.setattr(chat_endpoint._orchestrator, "execute_chat", engine)
    response = await app_client.post(
        "/v1/chat/completions",
        headers=auth_headers,
        json={"messages": [{"role": "user", "content": "Current question"}]},
    )

    assert response.status_code == 200, response.text
    assert response.json()["persisted"] is True
    memory_service.load_recent_history.assert_awaited_once()
    assert engine.await_args is not None
    assert engine.await_args.kwargs["history"] == [
        {"role": "user", "content": "replayable question"},
        {"role": "assistant", "content": "replayable reply"},
    ]
    assert (
        memory_service.append_completed_turn.await_args.kwargs["history"]
        == memory_service.load_recent_history.return_value
    )


@pytest.mark.unit
async def test_nonpersistent_completion_uses_request_history_without_memory(
    app_client, auth_headers, monkeypatch, memory_service
):
    engine = AsyncMock(return_value={"result": "Answer", "persistable": True})
    monkeypatch.setattr(chat_endpoint._orchestrator, "execute_chat", engine)
    prior = [{"role": "user", "content": "Previous question"}, {"role": "assistant", "content": "Previous answer"}]
    response = await app_client.post(
        "/v1/chat/completions",
        headers=auth_headers,
        json={
            "persist": False,
            "use_memories": False,
            "messages": [*prior, {"role": "user", "content": "Current question"}],
        },
    )

    assert response.status_code == 200
    assert response.json()["persisted"] is False
    assert engine.await_args is not None
    assert engine.await_args.kwargs["history"] == prior
    memory_service.resolve_scope.assert_not_awaited()
    memory_service.build_bounded_context.assert_not_awaited()


@pytest.mark.unit
async def test_nonpersistent_completion_can_use_saved_memories(app_client, auth_headers, monkeypatch, memory_service):
    memory_service.build_bounded_context.side_effect = None
    memory_service.build_bounded_context.return_value = MemoryContext(
        content="<relevant_information>Prefers FINANCE_DEMO</relevant_information>",
        recent_messages=(),
    )
    engine = AsyncMock(return_value={"result": "Answer", "persistable": True})
    monkeypatch.setattr(chat_endpoint._orchestrator, "execute_chat", engine)
    prior = [{"role": "user", "content": "Previous"}, {"role": "assistant", "content": "Reply"}]

    response = await app_client.post(
        "/v1/chat/completions",
        headers=auth_headers,
        json={"persist": False, "messages": [*prior, {"role": "user", "content": "preferred test database"}]},
    )

    assert response.status_code == 200, response.text
    assert response.json()["persisted"] is False
    assert engine.await_args is not None
    assert engine.await_args.kwargs["history"] == prior
    assert engine.await_args.kwargs["memory_context"] == (
        "<relevant_information>Prefers FINANCE_DEMO</relevant_information>"
    )
    memory_service.build_bounded_context.assert_awaited_once_with(
        memory_service.resolve_scope.return_value,
        "preferred test database",
    )
    memory_service.append_completed_turn.assert_not_awaited()


@pytest.mark.unit
async def test_persisted_completion_uses_bounded_memory_context(app_client, auth_headers, monkeypatch, memory_service):
    memory_service.build_bounded_context.side_effect = None
    memory_service.build_bounded_context.return_value = MemoryContext(
        content="<relevant_information>Prefers concise answers</relevant_information>",
        recent_messages=(),
    )
    engine = AsyncMock(return_value={"result": "Answer", "persistable": True})
    monkeypatch.setattr(chat_endpoint._orchestrator, "execute_chat", engine)

    response = await app_client.post(
        "/v1/chat/completions",
        headers=auth_headers,
        json={"messages": [{"role": "user", "content": "Current question"}]},
    )

    assert response.status_code == 200
    assert response.json()["memory_degraded"] is False
    assert engine.await_args is not None
    assert engine.await_args.kwargs["memory_context"] == (
        "<relevant_information>Prefers concise answers</relevant_information>"
    )
    memory_service.build_bounded_context.assert_awaited_once_with(
        memory_service.resolve_scope.return_value,
        "Current question",
        memory_service.load_recent_history.return_value,
    )


@pytest.mark.unit
async def test_context_outage_is_explicitly_degraded_and_fails_open(
    app_client, auth_headers, monkeypatch, memory_service
):
    memory_service.build_bounded_context.side_effect = AgentMemoryUnavailableError("Agent Memory is unavailable")
    engine = AsyncMock(return_value={"result": "Answer", "persistable": True})
    monkeypatch.setattr(chat_endpoint._orchestrator, "execute_chat", engine)

    response = await app_client.post(
        "/v1/chat/completions",
        headers=auth_headers,
        json={"messages": [{"role": "user", "content": "Current question"}]},
    )

    assert response.status_code == 200
    assert response.json()["memory_degraded"] is True
    assert response.json()["memory_failure"] == "retrieval"
    assert response.json()["memory_retryable"] is False
    assert engine.await_args is not None
    assert engine.await_args.kwargs["memory_context"] == ""


@pytest.mark.unit
async def test_context_authorization_failure_is_fail_closed(app_client, auth_headers, memory_service):
    memory_service.build_bounded_context.side_effect = AgentMemoryForbiddenError("Memory access is not permitted")
    response = await app_client.post(
        "/v1/chat/completions",
        headers=auth_headers,
        json={"messages": [{"role": "user", "content": "Current question"}]},
    )
    assert response.status_code == 403


@pytest.mark.unit
async def test_pending_write_outage_marks_current_completion_degraded(
    app_client, auth_headers, monkeypatch, memory_service
):
    memory_service.retry_pending_turns.side_effect = AgentMemoryUnavailableError("Agent Memory is unavailable")
    engine = AsyncMock(return_value={"result": "Answer", "persistable": True})
    monkeypatch.setattr(chat_endpoint._orchestrator, "execute_chat", engine)

    response = await app_client.post(
        "/v1/chat/completions",
        headers=auth_headers,
        json={"messages": [{"role": "user", "content": "Current question"}]},
    )

    assert response.status_code == 200
    assert response.json()["memory_degraded"] is True
    assert response.json()["memory_failure"] == "persistence"


@pytest.mark.unit
async def test_post_turn_outage_returns_answer_with_retryable_degraded_state(
    app_client, auth_headers, monkeypatch, memory_service
):
    monkeypatch.setattr(chat_endpoint, "_PERSIST_RETRY_DELAYS", ())
    memory_service.append_completed_turn.side_effect = AgentMemoryUnavailableError("Agent Memory is unavailable")
    monkeypatch.setattr(
        chat_endpoint._orchestrator,
        "execute_chat",
        AsyncMock(return_value={"result": "Delivered answer", "persistable": True}),
    )

    response = await app_client.post(
        "/v1/chat/completions",
        headers=auth_headers,
        json={"messages": [{"role": "user", "content": "Current question"}]},
    )

    assert response.status_code == 200
    assert response.json()["content"] == "Delivered answer"
    assert response.json()["persisted"] is False
    assert response.json()["memory_degraded"] is True
    assert response.json()["memory_failure"] == "persistence"
    assert response.json()["memory_retryable"] is True
    assert UUID(response.json()["memory_turn_id"])
    memory_service.queue_pending_turn.assert_awaited_once()
    memory_service.clear_pending_turn.assert_not_awaited()


@pytest.mark.unit
async def test_post_turn_retry_reuses_deterministic_turn_without_rerunning_model(
    app_client, auth_headers, monkeypatch, memory_service
):
    monkeypatch.setattr(chat_endpoint, "_PERSIST_RETRY_DELAYS", (0.0,))
    memory_service.append_completed_turn.side_effect = [AgentMemoryUnavailableError("temporary outage"), None]
    engine = AsyncMock(return_value={"result": "Delivered answer", "persistable": True})
    monkeypatch.setattr(chat_endpoint._orchestrator, "execute_chat", engine)

    response = await app_client.post(
        "/v1/chat/completions",
        headers=auth_headers,
        json={"messages": [{"role": "user", "content": "Current question"}]},
    )

    assert response.status_code == 200
    assert response.json()["persisted"] is True
    assert memory_service.append_completed_turn.await_count == 2
    first, second = memory_service.append_completed_turn.await_args_list
    assert first.kwargs["turn_id"] == second.kwargs["turn_id"]
    memory_service.queue_pending_turn.assert_awaited_once()
    memory_service.clear_pending_turn.assert_awaited_once()
    engine.assert_awaited_once()


@pytest.mark.unit
async def test_stream_write_outage_finishes_with_degraded_completion(
    app_client, auth_headers, monkeypatch, memory_service
):
    async def stream(**_kwargs):
        yield {"type": "stream", "content": "Delivered answer"}
        yield {"type": "_meta", "result": "Delivered answer", "persistable": True}

    monkeypatch.setattr(chat_endpoint._orchestrator, "execute_chat_stream", stream)
    monkeypatch.setattr(chat_endpoint, "_PERSIST_RETRY_DELAYS", ())
    memory_service.append_completed_turn.side_effect = AgentMemoryUnavailableError("Agent Memory is unavailable")

    response = await app_client.post(
        "/v1/chat/streams",
        headers=auth_headers,
        json={"messages": [{"role": "user", "content": "Current question"}]},
    )

    payloads = [_loads(payload) for payload in (await _collect_sse(response))[:-1]]
    completion = next(payload for payload in payloads if payload["type"] == "completion")
    assert completion["content"] == "Delivered answer"
    assert completion["persisted"] is False
    assert completion["memory_degraded"] is True
    assert completion["memory_failure"] == "persistence"
    assert completion["memory_retryable"] is True
    assert UUID(completion["memory_turn_id"])
    assert not [payload for payload in payloads if payload["type"] == "error"]
    memory_service.queue_pending_turn.assert_awaited_once()
    memory_service.clear_pending_turn.assert_not_awaited()


@pytest.mark.unit
async def test_history_rotation_rejects_a_stale_thread(app_client, auth_headers, memory_service):
    active = memory_service.resolve_scope.return_value
    response = await app_client.patch("/v1/chat/history", headers=auth_headers, json={"thread_id": str(uuid4())})
    assert response.status_code == 409
    memory_service.rotate_thread.assert_not_awaited()
    response = await app_client.patch(
        "/v1/chat/history", headers=auth_headers, json={"thread_id": active.active_thread.thread_id}
    )
    assert response.status_code == 200
    assert response.json()["cleared"] is True
    memory_service.rotate_thread.assert_awaited_once_with(active)


@pytest.mark.unit
async def test_history_unavailable_is_reported(app_client, auth_headers, memory_service):
    memory_service.resolve_scope.side_effect = AgentMemoryUnavailableError("Agent Memory is unavailable")
    response = await app_client.get("/v1/chat/history", headers=auth_headers)
    assert response.status_code == 503
    assert response.json() == {"detail": "Agent Memory is unavailable"}


@pytest.mark.unit
async def test_stream_conflict_is_retryable_after_chunks(app_client, auth_headers, monkeypatch, memory_service):
    async def stream(**_kwargs):
        yield {"type": "stream", "content": "answer"}
        yield {"type": "_meta", "result": "answer", "persistable": True}

    monkeypatch.setattr(chat_endpoint._orchestrator, "execute_chat_stream", stream)
    memory_service.append_completed_turn.side_effect = AgentMemoryConflictError("Conversation changed.")
    response = await app_client.post(
        "/v1/chat/streams",
        headers=auth_headers,
        json={"messages": [{"role": "user", "content": "Current question"}]},
    )
    payloads = await _collect_sse(response)
    assert _loads(payloads[1])["code"] == "conversation_conflict"
    assert payloads[2:] == ["[DONE]"]
    memory_service.queue_pending_turn.assert_awaited_once()
    memory_service.clear_pending_turn.assert_awaited_once()


@pytest.mark.unit
async def test_cancelled_stream_closes_orchestration_without_writing(monkeypatch, memory_service):
    closed = asyncio.Event()

    async def stream(**_kwargs):
        try:
            yield {"type": "stream", "content": "Partial response"}
            pytest.fail("Disconnected stream continued executing")
        finally:
            closed.set()

    monkeypatch.setattr(chat_endpoint._orchestrator, "execute_chat_stream", stream)
    context = MagicMock(workspace_key="user:test")
    body = chat_endpoint.ChatRequest.model_validate({"messages": [{"role": "user", "content": "Question"}]})
    response = await chat_endpoint.chat_stream(body, context, MagicMock())

    async def disconnected(send_event):
        if send_event.get("body"):
            raise OSError("Connection closed")

    with pytest.raises(OSError):
        await response.stream_response(disconnected)
    assert closed.is_set()
    memory_service.append_completed_turn.assert_not_awaited()


@pytest.mark.unit
async def test_incomplete_stream_does_not_append(app_client, auth_headers, monkeypatch, memory_service):
    async def stream(**_kwargs):
        yield {"type": "stream", "content": "Partial response"}
        yield {"type": "_meta", "result": "Partial response", "persistable": False}

    monkeypatch.setattr(chat_endpoint._orchestrator, "execute_chat_stream", stream)
    response = await app_client.post(
        "/v1/chat/streams",
        headers=auth_headers,
        json={"messages": [{"role": "user", "content": "Current question"}]},
    )
    completion = _loads((await _collect_sse(response))[1])
    assert completion["complete"] is False
    assert completion["persisted"] is False
    memory_service.append_completed_turn.assert_not_awaited()


@pytest.mark.unit
async def test_first_completed_turn_names_saved_conversation(app_client, auth_headers, monkeypatch, memory_service):
    engine = AsyncMock(return_value={"result": "Answer", "persistable": True})
    namer = AsyncMock(return_value="Oracle Table Setup")
    monkeypatch.setattr(chat_endpoint._orchestrator, "execute_chat", engine)
    monkeypatch.setattr(chat_endpoint, "_name_conversation", namer)
    response = await app_client.post(
        "/v1/chat/completions",
        headers=auth_headers,
        json={"messages": [{"role": "user", "content": "How do I create a table?"}]},
    )

    assert response.json()["persisted"] is True
    scope = memory_service.resolve_scope.return_value
    namer.assert_awaited_once()
    memory_service.set_conversation_title.assert_awaited_once_with(
        scope,
        UUID(scope.active_thread.thread_id),
        "Oracle Table Setup",
        only_if_untitled=True,
    )


@pytest.mark.unit
async def test_saved_conversations_can_be_listed_resumed_and_renamed(app_client, auth_headers, memory_service):
    thread_id = uuid4()
    scope = memory_service.resolve_scope.return_value
    memory_service.list_conversations.return_value = [SavedConversation(thread_id=thread_id, title="Previous chat")]
    response = await app_client.get("/v1/chat/conversations", headers=auth_headers)
    assert response.json() == [{"thread_id": str(thread_id), "title": "Previous chat", "created_at": None}]
    memory_service.resolve_scope.assert_not_awaited()

    response = await app_client.patch(f"/v1/chat/conversations/{thread_id}/resume", headers=auth_headers)
    assert response.status_code == 204
    memory_service.resume_thread.assert_awaited_once_with(scope, thread_id)

    response = await app_client.patch(
        f"/v1/chat/conversations/{thread_id}",
        headers=auth_headers,
        json={"title": "  My chat  "},
    )
    assert response.status_code == 204
    memory_service.set_conversation_title.assert_awaited_once_with(scope, thread_id, "My chat")


@pytest.mark.unit
async def test_delete_conversation_is_bound_to_active_thread(app_client, auth_headers, memory_service):
    scope = memory_service.resolve_scope.return_value
    response = await app_client.delete(f"/v1/chat/conversations/{uuid4()}", headers=auth_headers)
    assert response.status_code == 409
    memory_service.delete_thread.assert_not_awaited()

    response = await app_client.delete(f"/v1/chat/conversations/{scope.active_thread.thread_id}", headers=auth_headers)
    assert response.status_code == 204
    memory_service.delete_thread.assert_awaited_once_with(scope)


@pytest.mark.unit
async def test_memory_stores_report_model_and_availability(app_client, auth_headers, memory_service):
    unavailable = MemoryStoreConfig(
        alias="Semantic memory",
        embedding_model=MemoryEmbeddingModel(provider="openai", id="embed"),
        embedding_dimension=1536,
    )
    memory_service.list_stores.return_value = (
        MemoryStoreSummary(**default_memory_store().model_dump(), available=True),
        MemoryStoreSummary(
            **unavailable.model_dump(),
            available=False,
            unavailable_reason="The memory store's embedding model is disabled",
        ),
    )

    response = await app_client.get("/v1/chat/memory-stores", headers=auth_headers)

    assert response.status_code == 200
    assert response.json()[0]["search_strategy"] == "keyword"
    assert response.json()[1]["embedding_model"] == {"provider": "openai", "id": "embed"}
    assert response.json()[1]["available"] is False


@pytest.mark.unit
async def test_admin_can_create_vector_memory_store(app_client, auth_headers, memory_service):
    config = MemoryStoreConfig(
        alias="Semantic memory",
        description="Uses the selected embedding model",
        embedding_model=MemoryEmbeddingModel(provider="openai", id="embed"),
        embedding_dimension=1536,
    )
    memory_service.create_store.return_value = MemoryStoreRuntimeState(config, True)

    response = await app_client.post(
        "/v1/chat/memory-stores",
        headers=auth_headers,
        json={
            "alias": "Semantic memory",
            "description": "Uses the selected embedding model",
            "embedding_model": {"provider": "openai", "id": "embed"},
        },
    )

    assert response.status_code == 201, response.text
    assert response.json()["search_strategy"] == "vector"
    memory_service.create_store.assert_awaited_once()
    assert memory_service.create_store.await_args.kwargs["alias"] == "Semantic memory"
    assert memory_service.create_store.await_args.kwargs["embedding_model"].provider == "openai"


@pytest.mark.unit
async def test_forget_all_deletes_owned_memory_and_creates_fresh_thread(app_client, auth_headers, memory_service):
    scope = memory_service.resolve_scope.return_value

    response = await app_client.delete("/v1/chat/memory", headers=auth_headers)

    assert response.status_code == 204, response.text
    memory_service.delete_user_data.assert_awaited_once_with(scope)
    assert memory_service.resolve_scope.await_count == 2
