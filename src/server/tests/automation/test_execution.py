"""Tests for frozen Milestone 3 LLM execution."""

import hashlib
from unittest.mock import AsyncMock
from uuid import uuid4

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


@pytest.mark.unit
async def test_task_includes_only_snapshotted_skills_in_order(monkeypatch):
    invoke = AsyncMock(return_value=('{"answer":"ok"}', None))
    monkeypatch.setattr(execution, "_invoke_model", invoke)
    task = {
        "kind": "task",
        "agent": {"definition_id": AGENT_ID, "revision": 1},
        "input_schema": {"type": "object", "properties": {}},
        "instruction_template": "Answer the question",
        "expected_output": "An answer",
        "output_schema": {"type": "object", "properties": {"answer": {"type": "string"}}},
        "model": {"provider": "openai", "id": "test"},
    }
    snapshot = {
        "target": {"kind": "task"},
        "tasks": {
            "task": {
                "spec": task,
                "agent": {"spec": {"kind": "agent", "role": "Researcher", "instructions": "Be accurate."}},
                "resolved_model": {"provider": "openai", "id": "test"},
                "skills": [
                    {"definition_id": "skill-a", "revision": 2, "name": "First", "content": "First instruction"},
                    {"definition_id": "skill-b", "revision": 1, "name": "Second", "content": "Second instruction"},
                ],
            }
        },
    }
    result = await execute_frozen_step(snapshot, "task", {})
    assert result.output == {"answer": "ok"}
    assert result.instruction_sha256 == hashlib.sha256(b"Answer the question").hexdigest()
    assert invoke.await_args is not None
    prompt = invoke.await_args.args[1]
    assert prompt.index("skill-a revision 2") < prompt.index("skill-b revision 1")
    assert "First instruction" in prompt and "Second instruction" in prompt


@pytest.mark.unit
async def test_task_reads_only_its_bound_memory_as_job_owner(monkeypatch):
    owner = uuid4()
    load = AsyncMock(return_value="selected memory")
    invoke = AsyncMock(return_value=('{"answer":"ok"}', None))
    monkeypatch.setattr(execution, "load_context", load)
    monkeypatch.setattr(execution, "_invoke_model", invoke)
    snapshot = {
        "submitted_by": {"user_id": str(owner)},
        "target": {"kind": "task"},
        "tasks": {
            "task": {
                "spec": {
                    "kind": "task",
                    "agent": {"definition_id": AGENT_ID, "revision": 1},
                    "input_schema": {"type": "object", "properties": {}},
                    "instruction_template": "Answer",
                    "expected_output": "Answer",
                    "output_schema": {"type": "object", "properties": {"answer": {"type": "string"}}},
                    "model": {"provider": "openai", "id": "test"},
                    "agent_memory": [{"memory_store_id": "AIO_MEMORY_X", "access": "read"}],
                },
                "agent": {"spec": {"kind": "agent", "role": "Researcher", "instructions": "Be accurate."}},
                "resolved_model": {"provider": "openai", "id": "test"},
            }
        },
    }
    await execute_frozen_step(snapshot, "task", {})
    assert load.await_args is not None
    assert invoke.await_args is not None
    assert load.await_args.args[0] == owner
    assert [binding.memory_store_id for binding in load.await_args.args[1]] == ["AIO_MEMORY_X"]
    assert "selected memory" in invoke.await_args.args[1]
    load.reset_mock()
    snapshot["use_agent_memory"] = False
    await execute_frozen_step(snapshot, "task", {})
    load.assert_not_awaited()


@pytest.mark.unit
async def test_agent_receives_only_its_pinned_sandbox(monkeypatch):
    owner = uuid4()
    invoke = AsyncMock(return_value=('{"answer":"ok"}', None))
    monkeypatch.setattr(execution, "_invoke_model", invoke)
    profile_id = "aio_execution_profile_" + "b" * 32
    snapshot = {
        "submitted_by": {"user_id": str(owner)},
        "target": {"kind": "task"},
        "tasks": {
            "task": {
                "spec": {
                    "kind": "task",
                    "agent": {"definition_id": AGENT_ID, "revision": 1},
                    "input_schema": {"type": "object", "properties": {}},
                    "instruction_template": "Answer",
                    "expected_output": "Answer",
                    "output_schema": {"type": "object", "properties": {}},
                    "model": {"provider": "openai", "id": "test"},
                    "execution_profile": {"definition_id": profile_id, "revision": 2},
                },
                "agent": {"spec": {"kind": "agent", "role": "Researcher", "instructions": "Be accurate."}},
                "resolved_model": {"provider": "openai", "id": "test"},
                "resolved_profile": {
                    "spec": {
                        "kind": "execution_profile",
                        "runner": "local",
                        "image": "example/image@sha256:" + "a" * 64,
                    }
                },
            }
        },
    }
    await execute_frozen_step(snapshot, "task", {})
    assert invoke.await_args is not None
    assert [tool.name for tool in invoke.await_args.kwargs["tools"]] == ["sandbox_execute"]


@pytest.mark.unit
async def test_llm_guardrail_records_score_and_usage(monkeypatch):
    monkeypatch.setattr(
        execution,
        "_invoke_model",
        AsyncMock(return_value=('{"score": 0.8, "reason": "Accepted"}', {"total_tokens": 42})),
    )
    binding = {
        "placement": "output",
        "spec": {
            "mode": "llm_judge",
            "configuration": {
                "prompt_template": "Assess the answer",
                "score_threshold": 0.7,
                "fail_open": False,
            },
        },
        "resolved_model": {"provider": "openai", "id": "judge"},
    }
    result = await execution._run_guardrails([binding], "output", {"answer": "test"})
    assert result[0]["passed"] is True
    assert result[0]["score"] == 0.8
    assert result[0]["usage"] == {"total_tokens": 42}


@pytest.mark.unit
async def test_llm_guardrail_failure_respects_fail_open(monkeypatch):
    monkeypatch.setattr(execution, "_invoke_model", AsyncMock(side_effect=RuntimeError("provider error")))
    binding = {
        "placement": "input",
        "spec": {
            "mode": "llm_judge",
            "configuration": {
                "prompt_template": "Assess",
                "score_threshold": 0.5,
                "fail_open": False,
            },
        },
        "resolved_model": {"provider": "openai", "id": "judge"},
    }
    result = await execution._run_guardrails([binding], "input", {})
    assert result[0]["status"] == "ERROR"
    assert result[0]["passed"] is False
