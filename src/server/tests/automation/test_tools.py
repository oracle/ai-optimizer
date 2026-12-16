"""Worker tool selection and authorization."""

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastmcp import Client, FastMCP
from fastmcp.server.dependencies import get_access_token as get_fastmcp_access_token
from mcp.server.auth.middleware.auth_context import get_access_token

from server.app.automation import tools
from server.app.automation.schemas import TaskDefinition


@pytest.mark.unit
async def test_selected_tool_uses_current_principal_and_rejects_changed_schema(monkeypatch):
    owner = uuid4()
    schema = {"type": "object", "properties": {"question": {"type": "string"}}, "required": ["question"]}
    digest = hashlib.sha256(json.dumps(schema, separators=(",", ":"), sort_keys=True).encode()).hexdigest()
    selected = SimpleNamespace(name="chosen", description="Chosen tool", parameters=schema)
    unselected = SimpleNamespace(name="other", description="Other tool", parameters=schema)
    monkeypatch.setattr(tools.mcp, "list_tools", AsyncMock(return_value=[selected, unselected]))
    monkeypatch.setattr(tools, "ensure_workspace", AsyncMock())
    monkeypatch.setattr(
        tools,
        "get_user_by_id",
        AsyncMock(return_value=SimpleNamespace(status="active", role="member", subject="subject", username="owner")),
    )

    async def call_tool(name, arguments):
        identity = get_access_token()
        assert identity is not None
        assert identity.client_id == str(owner)
        assert identity.claims is not None
        assert identity.claims["roles"] == ["member"]
        assert name == "chosen"
        return arguments["question"]

    monkeypatch.setattr(tools.mcp, "call_tool", call_tool)
    task = TaskDefinition.model_validate(
        {
            "kind": "task",
            "input_schema": {"type": "object", "properties": {}},
            "instruction_template": "Run",
            "expected_output": "Answer",
            "output_schema": {"type": "object", "properties": {}},
            "tools": [{"name": "chosen", "schema_hash": digest}],
        }
    )
    available = await tools.selected_tools(task, owner)
    assert [tool.name for tool in available] == ["chosen"]
    assert await available[0].ainvoke({"question": "hello"}) == "hello"
    selected.parameters = {**schema, "description": "changed"}
    with pytest.raises(ValueError, match="changed"):
        await tools.selected_tools(task, owner)


@pytest.mark.unit
async def test_real_in_process_mcp_tool_receives_job_principal(monkeypatch):
    owner = uuid4()
    server = FastMCP("worker-test")

    @server.tool
    def verify_principal(question: str) -> str:
        token = get_fastmcp_access_token()
        assert token is not None
        return f"{token.client_id}:{question}"

    catalog = await server.list_tools()
    schema = catalog[0].parameters
    digest = hashlib.sha256(json.dumps(schema, separators=(",", ":"), sort_keys=True).encode()).hexdigest()
    async with Client(server) as client:
        wire_tools = await client.list_tools()
    wire_schema = wire_tools[0].model_dump(by_alias=True, mode="json")["inputSchema"]
    assert digest == hashlib.sha256(json.dumps(wire_schema, separators=(",", ":"), sort_keys=True).encode()).hexdigest()
    monkeypatch.setattr(tools, "mcp", server)
    monkeypatch.setattr(tools, "ensure_workspace", AsyncMock())
    monkeypatch.setattr(
        tools,
        "get_user_by_id",
        AsyncMock(return_value=SimpleNamespace(status="active", role="member", subject="s", username="owner")),
    )
    task = TaskDefinition.model_validate(
        {
            "kind": "task",
            "input_schema": {"type": "object", "properties": {}},
            "instruction_template": "Run",
            "expected_output": "Answer",
            "output_schema": {"type": "object", "properties": {}},
            "tools": [{"name": "verify_principal", "schema_hash": digest}],
        }
    )
    selected = await tools.selected_tools(task, owner)
    assert str(owner) in await selected[0].ainvoke({"question": "hello"})
