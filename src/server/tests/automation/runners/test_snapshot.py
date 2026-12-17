"""Python guardrail profiles are validated and frozen at submission."""

from types import SimpleNamespace
from typing import cast
from uuid import uuid4

import oracledb
import pytest

from server.app.automation import jobs
from server.app.automation.schemas import (
    AgentDefinition,
    DefinitionReference,
    ExecutionProfileDefinition,
    GuardrailAttachment,
    GuardrailDefinition,
    ModelBinding,
    PythonGuardrailConfig,
    TaskDefinition,
)
from server.app.core.settings import settings


@pytest.mark.unit
async def test_python_guardrail_profile_is_pinned_and_disabled_by_default(monkeypatch):
    agent_id, task_id, guardrail_id, profile_id = (
        f"aio_{kind}_{uuid4().hex}" for kind in ("agent", "task", "guardrail", "execution_profile")
    )
    agent = AgentDefinition(kind="agent", role="Agent", instructions="Follow the task")
    task = TaskDefinition(
        kind="task",
        agent=DefinitionReference(definition_id=agent_id, revision=1),
        model=ModelBinding(provider="test", id="model"),
        input_schema={"type": "object", "properties": {}},
        instruction_template="Run",
        expected_output="JSON",
        output_schema={"type": "object", "properties": {}},
        guardrails=(
            GuardrailAttachment(
                guardrail=DefinitionReference(definition_id=guardrail_id, revision=1), placement="output"
            ),
        ),
    )
    profile = ExecutionProfileDefinition(
        kind="execution_profile", image="example/image@sha256:" + "a" * 64, runner="local"
    )
    guardrail = GuardrailDefinition(
        kind="guardrail",
        mode="python",
        configuration=PythonGuardrailConfig(code="def check(value): return {}"),
        execution_profile=DefinitionReference(definition_id=profile_id, revision=3),
    )
    definitions = {
        task_id: ("Task", "task", 1, task),
        agent_id: ("Agent", "agent", 1, agent),
        guardrail_id: ("Guard", "guardrail", 1, guardrail),
        profile_id: ("Sandbox", "execution_profile", 3, profile),
    }

    async def revision(_conn, definition_id, _revision, **_kwargs):
        return definitions[definition_id]

    model = SimpleNamespace(
        status="available",
        max_input_tokens=1000,
        temperature=None,
        top_p=None,
        max_tokens=None,
        frequency_penalty=None,
        presence_penalty=None,
    )
    monkeypatch.setattr(jobs, "_definition_revision", revision)
    monkeypatch.setattr(jobs, "find_model", lambda *_args, **_kwargs: model)
    monkeypatch.setattr(settings, "automation_local_runner_enabled", False)
    with pytest.raises(jobs.JobSubmissionError, match="disabled"):
        await jobs._snapshot_task(cast(oracledb.AsyncConnection, None), task_id, 1, uuid4())
    monkeypatch.setattr(settings, "automation_local_runner_enabled", True)
    snapshot = await jobs._snapshot_task(cast(oracledb.AsyncConnection, None), task_id, 1, uuid4())
    saved = snapshot["guardrails"][0]["resolved_profile"]
    assert saved["definition_id"] == profile_id and saved["revision"] == 3
    assert saved["spec"]["image"] == profile.image
