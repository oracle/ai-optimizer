"""Tests for strict automation definition schemas."""

from uuid import uuid4

import pytest
from pydantic import ValidationError

from server.app.automation.schemas import (
    AgentDefinition,
    DefinitionReference,
    ExecutionProfileDefinition,
    GuardrailDefinition,
    PipelineDefinition,
    TaskDefinition,
    canonical_spec_hash,
    definition_dependencies,
    generate_definition_id,
    parse_definition_spec,
)


def _object_schema(*names: str) -> dict:
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {name: {"type": "string"} for name in names},
        "required": list(names),
        "additionalProperties": False,
    }


@pytest.mark.unit
def test_agent_schema_is_strict_and_hash_is_canonical():
    spec = AgentDefinition(kind="agent", role="Researcher", instructions="Use evidence.")
    same = parse_definition_spec(
        {"instructions": "Use evidence.", "role": "Researcher", "kind": "agent", "schema_version": 1}
    )

    assert canonical_spec_hash(spec) == canonical_spec_hash(same)
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        AgentDefinition.model_validate(
            {"kind": "agent", "role": "Researcher", "instructions": "Use evidence.", "surprise": True}
        )


@pytest.mark.unit
def test_task_template_requires_declared_required_inputs():
    with pytest.raises(ValidationError, match="missing from input_schema: repository"):
        TaskDefinition(
            kind="task",
            input_schema=_object_schema("software"),
            instruction_template="Inspect {{ repository }}",
            expected_output="A report",
            output_schema=_object_schema("report"),
        )

    with pytest.raises(ValidationError, match="placeholders only"):
        TaskDefinition(
            kind="task",
            input_schema=_object_schema("software"),
            instruction_template="{% for item in software %}{{ item }}{% endfor %}",
            expected_output="A report",
            output_schema=_object_schema("report"),
        )


@pytest.mark.unit
def test_task_requires_model_and_agent_together_and_extracts_dependencies():
    agent = DefinitionReference(definition_id="aio_agent_" + "a" * 32, revision=2)
    skill = DefinitionReference(definition_id="aio_skill_" + "b" * 32, revision=1)
    with pytest.raises(ValidationError, match="agent tasks require a model"):
        TaskDefinition(
            kind="task",
            agent=agent,
            input_schema=_object_schema("question"),
            instruction_template="Answer {{ question }}",
            expected_output="An answer",
            output_schema=_object_schema("answer"),
        )

    task = TaskDefinition.model_validate(
        {
            "kind": "task",
            "agent": agent,
            "input_schema": _object_schema("question"),
            "instruction_template": "Answer {{ question }}",
            "expected_output": "An answer",
            "output_schema": _object_schema("answer"),
            "model": {"provider": "openai", "id": "gpt-test"},
            "skills": (skill,),
        }
    )
    assert [(item.definition_id, kind, relation) for item, kind, relation in definition_dependencies(task)] == [
        (agent.definition_id, "agent", "agent"),
        (skill.definition_id, "skill", "skill"),
    ]


@pytest.mark.unit
def test_pipeline_rejects_cycles_and_invalid_output_mapping():
    first = {"name": "first", "task": {"definition_id": "aio_task_" + "1" * 32, "revision": 1}}
    second = {"name": "second", "task": {"definition_id": "aio_task_" + "2" * 32, "revision": 1}}
    with pytest.raises(ValidationError, match="acyclic"):
        PipelineDefinition.model_validate(
            {
                "kind": "pipeline",
                "input_schema": _object_schema("software"),
                "nodes": (first, second),
                "edges": (
                    {
                        "source": "first",
                        "source_output": "result",
                        "target": "second",
                        "target_input": "input",
                    },
                    {
                        "source": "second",
                        "source_output": "result",
                        "target": "first",
                        "target_input": "input",
                    },
                ),
                "outputs": {"result": "second.result"},
            }
        )

    pipeline = PipelineDefinition.model_validate(
        {
            "kind": "pipeline",
            "input_schema": _object_schema("software"),
            "nodes": (first,),
            "edges": (
                {
                    "source": "$input",
                    "source_output": "software",
                    "target": "first",
                    "target_input": "software",
                },
            ),
            "outputs": {"result": "first.result"},
        }
    )
    assert pipeline.edges[0].source == "$input"

    with pytest.raises(ValidationError, match="only one mapping"):
        PipelineDefinition.model_validate(
            {
                "kind": "pipeline",
                "input_schema": _object_schema("software", "repository"),
                "nodes": (first,),
                "edges": (
                    {
                        "source": "$input",
                        "source_output": "software",
                        "target": "first",
                        "target_input": "software",
                    },
                    {
                        "source": "$input",
                        "source_output": "repository",
                        "target": "first",
                        "target_input": "software",
                    },
                ),
                "outputs": {"result": "first.result"},
            }
        )

    with pytest.raises(ValidationError, match="node.output"):
        PipelineDefinition.model_validate(
            {
                "kind": "pipeline",
                "input_schema": _object_schema("software"),
                "nodes": (first,),
                "outputs": {"result": "missing.result"},
            }
        )


@pytest.mark.unit
def test_execution_profile_requires_digest_and_definition_id_is_name_independent():
    with pytest.raises(ValidationError, match="immutable sha256 digest"):
        ExecutionProfileDefinition(kind="execution_profile", image="example/tool:latest", runner="local")

    profile = ExecutionProfileDefinition(
        kind="execution_profile",
        image=f"example/tool@sha256:{'f' * 64}",
        runner="local",
    )
    assert profile.network == "disabled"
    definition_id = generate_definition_id("execution_profile", uuid4())
    assert definition_id.startswith("aio_execution_profile_")


@pytest.mark.unit
def test_guardrail_configuration_must_match_mode():
    with pytest.raises(ValidationError, match="does not match regex"):
        GuardrailDefinition.model_validate(
            {
                "kind": "guardrail",
                "mode": "regex",
                "configuration": {"field": "score", "minimum": 0},
            }
        )

    guardrail = GuardrailDefinition.model_validate(
        {
            "kind": "guardrail",
            "mode": "llm_judge",
            "configuration": {
                "model": {"provider": "openai", "id": "judge"},
                "prompt_template": "Score the result",
                "score_threshold": 0.8,
            },
        }
    )
    assert guardrail.configuration.model_dump()["fail_open"] is False
