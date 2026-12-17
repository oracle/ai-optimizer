"""Tests for automation catalog preflight validation."""

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from server.app.automation.schemas import TaskDefinition
from server.app.automation.validation import validate_definition
from server.app.core.settings import settings
from server.app.database.schemas import DatabaseConfig


def _task(**updates) -> TaskDefinition:
    values = {
        "kind": "task",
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
    }
    values.update(updates)
    return TaskDefinition.model_validate(values)


@pytest.mark.unit
async def test_validation_reports_unavailable_model():
    spec = _task(
        agent={"definition_id": "aio_agent_" + "a" * 32, "revision": 1},
        model={"provider": "openai", "id": "missing"},
    )
    with (
        patch("server.app.automation.validation.repository.validate_dependencies", new_callable=AsyncMock),
        patch("server.app.automation.validation.find_model", return_value=None),
    ):
        issues = await validate_definition(spec)

    assert [(issue.field, issue.message) for issue in issues] == [("model", "Selected model does not exist")]


@pytest.mark.unit
async def test_validation_reports_stale_vector_and_memory_bindings(monkeypatch):
    spec = _task(
        vector_stores=({"database_alias": "DATA", "vector_store": "MISSING"},),
        agent_memory=({"memory_store_id": "AIO_MEMORY_X", "access": "read"},),
    )
    original_databases = settings.database_configs
    settings.database_configs = [DatabaseConfig(alias="DATA", usable=True)]
    monkeypatch.setattr(
        "server.app.automation.validation.get_agent_memory_lifecycle",
        lambda: SimpleNamespace(stores=()),
    )
    try:
        issues = await validate_definition(spec)
    finally:
        settings.database_configs = original_databases

    assert {issue.field for issue in issues} == {"vector_stores.0", "agent_memory.0"}


@pytest.mark.unit
async def test_validation_reports_missing_and_changed_tools():
    live_schema = {"type": "object", "properties": {"query": {"type": "string"}}}
    live_hash = hashlib.sha256(json.dumps(live_schema, separators=(",", ":"), sort_keys=True).encode()).hexdigest()
    spec = _task(
        tools=(
            {"name": "missing", "schema_hash": "a" * 64},
            {"name": "changed", "schema_hash": "b" * 64},
            {"name": "current", "schema_hash": live_hash},
        )
    )
    tools = [
        MagicMock(model_dump=lambda name=name, **_kwargs: {"name": name, "inputSchema": live_schema})
        for name in ("changed", "current")
    ]

    class CatalogClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def list_tools(self):
            return tools

    with patch("server.app.automation.validation.Client", return_value=CatalogClient()):
        issues = await validate_definition(spec)

    assert issues[0].field == "tools.0" and issues[0].message == "Selected tool does not exist"
    assert issues[1].field == "tools.1" and "saved " + "b" * 64 in issues[1].message
    assert "current " in issues[1].message
