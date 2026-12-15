"""Tests for frozen Milestone 3 LLM execution."""

from unittest.mock import AsyncMock

import pytest

from server.app.automation import execution
from server.app.automation.execution import StepExecutionError, execute_frozen_step

AGENT_ID = f"aio_agent_{'a' * 32}"


@pytest.mark.unit
async def test_direct_agent_uses_frozen_model_and_returns_text(monkeypatch):
    invoke = AsyncMock(return_value=("Hello from the agent", {"total_tokens": 12}))
    monkeypatch.setattr(execution, "_invoke_model", invoke)
    snapshot = {
        "target": {
            "kind": "agent",
            "spec": {
                "kind": "agent",
                "role": "Researcher",
                "instructions": "Use evidence.",
                "default_model": {"provider": "openai", "id": "configured"},
            },
            "resolved_model": {
                "provider": "openai",
                "id": "frozen",
                "parameters": {"temperature": 0.2},
            },
        }
    }

    result = await execute_frozen_step(snapshot, "agent", {"prompt": "Why?"})

    assert result.output == {"output": "Hello from the agent"}
    assert result.usage == {"total_tokens": 12}
    assert invoke.await_args is not None
    assert invoke.await_args.args[0].id == "frozen"
    assert "Role: Researcher" in invoke.await_args.args[1]
    assert "Why?" in invoke.await_args.args[1]


@pytest.mark.unit
async def test_task_rejects_non_json_model_output(monkeypatch):
    monkeypatch.setattr(execution, "_invoke_model", AsyncMock(return_value=("not json", None)))
    snapshot = {
        "target": {"kind": "task"},
        "tasks": {
            "task": {
                "spec": {
                    "kind": "task",
                    "agent": {"definition_id": AGENT_ID, "revision": 1},
                    "input_schema": {
                        "type": "object",
                        "properties": {"question": {"type": "string"}},
                        "required": ["question"],
                    },
                    "instruction_template": "Answer {{ question }}",
                    "expected_output": "An answer",
                    "output_schema": {
                        "type": "object",
                        "properties": {"answer": {"type": "string"}},
                        "required": ["answer"],
                    },
                    "model": {"provider": "openai", "id": "configured"},
                },
                "agent": {
                    "spec": {
                        "kind": "agent",
                        "role": "Researcher",
                        "instructions": "Use evidence.",
                    }
                },
                "resolved_model": {"provider": "openai", "id": "frozen", "parameters": {}},
            }
        },
    }

    with pytest.raises(StepExecutionError, match="valid JSON") as raised:
        await execute_frozen_step(snapshot, "task", {"question": "Why?"})

    assert raised.value.category == "INVALID_OUTPUT"
