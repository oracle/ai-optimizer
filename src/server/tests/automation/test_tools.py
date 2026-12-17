"""Worker tool selection and authorization."""

import hashlib
import json
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastmcp import Client, FastMCP

from server.app.auth.job_principal import job_principal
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
        identity = job_principal.get()
        assert identity is not None
        assert identity.user_id == owner
        assert identity.role == "member"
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
    assert job_principal.get() is None
    selected.parameters = {**schema, "description": "changed"}
    with pytest.raises(ValueError, match="changed"):
        await tools.selected_tools(task, owner)


@pytest.mark.unit
async def test_real_in_process_mcp_tool_receives_job_principal(monkeypatch):
    owner = uuid4()
    server = FastMCP("worker-test")

    @server.tool
    def verify_principal(question: str) -> str:
        principal = job_principal.get()
        assert principal is not None
        return f"{principal.user_id}:{question}"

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
    assert job_principal.get() is None


async def test_internal_principal_cannot_invoke_admin_tool(monkeypatch):
    from server.app.mcp.proxies.sqlcl import _admin_tool_auth

    owner = uuid4()
    server = FastMCP("worker-admin-test")

    @server.tool(auth=_admin_tool_auth)
    def privileged() -> str:
        return "ok"

    from server.app.auth.job_principal import JobPrincipal
    from server.app.auth.models import workspace_key

    reset = job_principal.set(JobPrincipal(owner, "admin", "owner", workspace_key(owner)))
    try:
        admin_tools = await server.list_tools()
    finally:
        job_principal.reset(reset)
    assert len(admin_tools) == 1
    schema = admin_tools[0].parameters
    digest = hashlib.sha256(json.dumps(schema, separators=(",", ":"), sort_keys=True).encode()).hexdigest()
    monkeypatch.setattr(tools, "mcp", server)
    monkeypatch.setattr(tools, "ensure_workspace", AsyncMock())
    user = SimpleNamespace(status="active", role="member", username="owner")
    monkeypatch.setattr(tools, "get_user_by_id", AsyncMock(return_value=user))
    task = TaskDefinition.model_validate(
        {
            "kind": "task",
            "input_schema": {"type": "object", "properties": {}},
            "instruction_template": "Run",
            "expected_output": "Answer",
            "output_schema": {"type": "object", "properties": {}},
            "tools": [{"name": "privileged", "schema_hash": digest}],
        }
    )
    with pytest.raises(ValueError, match="unavailable"):
        await tools.selected_tools(task, owner)
    user.role = "admin"
    available = await tools.selected_tools(task, owner)
    assert "ok" in await available[0].ainvoke({})
    user.role = "member"
    with pytest.raises(Exception):
        await available[0].ainvoke({})


async def test_catalog_uses_verified_role_for_tool_visibility(monkeypatch):
    from server.app.api.v1.endpoints import automation
    from server.app.mcp.proxies.sqlcl import _admin_tool_auth

    server = FastMCP("catalog-role-test")

    @server.tool(auth=_admin_tool_auth)
    def privileged() -> str:
        return "ok"

    monkeypatch.setattr(automation, "mcp", server)
    owner = uuid4()
    principal = SimpleNamespace(user_id=owner, username="owner", roles=frozenset({"admin"}))
    context = SimpleNamespace(principal=principal, workspace_key="user:" + str(owner))
    admin_tools = await automation._with_principal(cast(Any, context), automation._safe_tool_entries)
    assert [tool.name for tool in admin_tools] == ["privileged"]
    assert admin_tools[0].metadata["required_role"] == "admin"
    principal.roles = frozenset({"member"})
    member_tools = await automation._with_principal(cast(Any, context), automation._safe_tool_entries)
    assert member_tools == ()
