"""Tests for cross-revision pipeline data contracts."""

import pytest

from server.app.automation.repository import DefinitionReferenceError, _validate_pipeline_contract
from server.app.automation.schemas import PipelineDefinition, TaskDefinition


def _schema(**fields: str) -> dict:
    return {
        "type": "object",
        "properties": {name: {"type": field_type} for name, field_type in fields.items()},
        "required": list(fields),
    }


def _task() -> TaskDefinition:
    return TaskDefinition(
        kind="task",
        input_schema=_schema(question="string"),
        instruction_template="Answer {{ question }}",
        expected_output="An answer",
        output_schema=_schema(answer="string"),
    )


def _pipeline(edges: list[dict]) -> PipelineDefinition:
    return PipelineDefinition.model_validate(
        {
            "kind": "pipeline",
            "input_schema": _schema(question="string"),
            "nodes": [{"name": "research", "task": {"definition_id": f"aio_task_{'1' * 32}", "revision": 1}}],
            "edges": edges,
            "outputs": {"answer": "research.answer"},
        }
    )


@pytest.mark.unit
def test_pipeline_contract_accepts_explicit_input_mapping():
    pipeline = _pipeline(
        [{"source": "$input", "source_output": "question", "target": "research", "target_input": "question"}]
    )

    _validate_pipeline_contract(pipeline, {"research": _task()})


@pytest.mark.unit
def test_pipeline_contract_rejects_missing_required_mapping():
    with pytest.raises(DefinitionReferenceError, match="missing mappings for required inputs: question"):
        _validate_pipeline_contract(_pipeline([]), {"research": _task()})


@pytest.mark.unit
def test_pipeline_contract_rejects_unknown_or_incompatible_fields():
    unknown = _pipeline(
        [{"source": "$input", "source_output": "missing", "target": "research", "target_input": "question"}]
    )
    with pytest.raises(DefinitionReferenceError, match="unknown field 'missing'"):
        _validate_pipeline_contract(unknown, {"research": _task()})

    incompatible = PipelineDefinition.model_validate(
        {
            **_pipeline([]).model_dump(mode="json"),
            "input_schema": _schema(question="integer"),
            "edges": [
                {"source": "$input", "source_output": "question", "target": "research", "target_input": "question"}
            ],
        }
    )
    with pytest.raises(DefinitionReferenceError, match="is incompatible"):
        _validate_pipeline_contract(incompatible, {"research": _task()})
