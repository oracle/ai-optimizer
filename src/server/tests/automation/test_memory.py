"""Worker Agent Memory read and write permissions."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from server.app.automation import memory
from server.app.automation.schemas import AgentMemoryBinding


@pytest.mark.unit
async def test_worker_uses_only_selected_memory_stores_and_permissions(monkeypatch):
    owner, step = uuid4(), uuid4()
    service = SimpleNamespace(
        resolve_job_scope=AsyncMock(side_effect=lambda user, store, **_kwargs: (user, store)),
        build_bounded_context=AsyncMock(return_value=SimpleNamespace(content="selected result")),
        load_recent_history=AsyncMock(return_value=()),
        append_completed_turn=AsyncMock(),
    )
    monkeypatch.setattr(memory, "get_agent_memory_service", lambda: service)
    monkeypatch.setattr(memory, "get_user_by_id", AsyncMock(return_value=SimpleNamespace(status="active")))
    bindings = (
        AgentMemoryBinding(memory_store_id="MEM_READ", access="read"),
        AgentMemoryBinding(memory_store_id="MEM_WRITE", access="append"),
    )
    context = await memory.load_context(owner, bindings, "question")
    assert "MEM_READ" in context and "MEM_WRITE" not in context
    await memory.append_result(owner, step, bindings, {"question": "hello"}, {"answer": "world"})
    assert service.resolve_job_scope.await_args_list[0].args == (owner, "MEM_READ")
    assert service.resolve_job_scope.await_args_list[1].args == (owner, "MEM_WRITE")
    assert service.resolve_job_scope.await_args_list[1].kwargs == {"step_id": step}
    assert service.build_bounded_context.await_count == 1
    assert service.append_completed_turn.await_count == 1


@pytest.mark.unit
async def test_disabled_owner_cannot_access_memory(monkeypatch):
    monkeypatch.setattr(memory, "get_user_by_id", AsyncMock(return_value=SimpleNamespace(status="disabled")))
    with pytest.raises(ValueError, match="not active"):
        await memory.load_context(uuid4(), (AgentMemoryBinding(memory_store_id="MEM_READ"),), "question")
