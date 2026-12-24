"""Agent Memory access for the server-verified owner of a job."""

import json
from uuid import UUID, uuid5

from server.app.agent_memory.service import get_agent_memory_service
from server.app.auth.repository import get_user_by_id

from .schemas import AgentMemoryBinding

_TURN_NAMESPACE = UUID("e478089a-b1e8-4e04-90d6-75fc1151863c")


async def load_context(user_id: UUID, bindings: tuple[AgentMemoryBinding, ...], query: str) -> str:
    user = await get_user_by_id(user_id)
    if user is None or user.status != "active":
        raise ValueError("The job owner is not active")
    service = get_agent_memory_service()
    contexts = []
    for binding in bindings:
        if binding.access not in {"read", "read_write"}:
            continue
        scope = await service.resolve_job_scope(user_id, binding.memory_store_id)
        context = await service.build_bounded_context(scope, query)
        recent = await service.load_recent_history(scope)
        contexts.append(
            {
                "store_id": binding.memory_store_id,
                "content": context.content,
                "recent_messages": [
                    {"role": message.role, "content": message.content}
                    for message in recent
                    if message.history_enabled and message.role in ("user", "assistant")
                ],
            }
        )
    return json.dumps(contexts, ensure_ascii=False)


async def append_result(
    user_id: UUID, step_id: UUID, bindings: tuple[AgentMemoryBinding, ...], task_input: dict, output: dict
) -> None:
    user = await get_user_by_id(user_id)
    if user is None or user.status != "active":
        raise ValueError("The job owner is not active")
    service = get_agent_memory_service()
    for binding in bindings:
        if binding.access not in {"append", "read_write"}:
            continue
        scope = await service.resolve_job_scope(user_id, binding.memory_store_id, step_id=step_id)
        await service.append_completed_turn(
            scope,
            turn_id=uuid5(_TURN_NAMESPACE, f"{step_id}:{binding.memory_store_id}"),
            user_content=json.dumps(task_input, ensure_ascii=False),
            assistant_content=json.dumps(output, ensure_ascii=False),
            assistant_metadata={"source": "automation", "step_id": str(step_id)},
        )
