"""Build per-job MCP tools under the submitting user's current authority."""

import hashlib
import json
from uuid import UUID

from langchain_core.tools import StructuredTool
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken

from server.app.auth.models import workspace_key
from server.app.auth.repository import get_user_by_id
from server.app.auth.workspace import ensure_workspace
from server.app.automation.telemetry import operation
from server.app.core.mcp import mcp

from .retrieval import retrieve_context
from .schemas import TaskDefinition


async def selected_tools(task: TaskDefinition, user_id: UUID) -> list[StructuredTool]:
    """Resolve only named tools and verify their saved input-schema hashes."""
    key = workspace_key(user_id)
    await ensure_workspace(key)
    user = await get_user_by_id(user_id)
    if user is None or user.status != "active":
        raise ValueError("The submitting user is not active")
    identity = AccessToken(
        token="",
        client_id=str(user_id),
        scopes=[],
        subject=user.subject or user.username,
        claims={"roles": [user.role], "username": user.username, "workspace": key},
    )
    reset = auth_context_var.set(AuthenticatedUser(identity))
    try:
        catalog = {tool.name: tool for tool in await mcp.list_tools()}
    finally:
        auth_context_var.reset(reset)
    selected = []
    for binding in task.tools:
        tool = catalog.get(binding.name)
        if tool is None:
            raise ValueError(f"Selected tool {binding.name} is unavailable")
        schema = tool.parameters
        digest = hashlib.sha256(json.dumps(schema, separators=(",", ":"), sort_keys=True).encode()).hexdigest()
        if digest != binding.schema_hash:
            raise ValueError(f"Selected tool {binding.name} changed its input schema")

        def bind_tool(tool_name):
            async def call_tool(**arguments):
                return await invoke_tool(tool_name, arguments)

            return call_tool

        @operation("tool.invoke")
        async def invoke_tool(tool_name, arguments):
            user = await get_user_by_id(user_id)
            if user is None or user.status != "active":
                raise ValueError("The submitting user is not active")
            if tool_name == "optimizer_vs_discovery":
                return json.dumps([item.model_dump() for item in task.vector_stores])
            if tool_name == "optimizer_vs_retriever":
                if not task.vector_stores:
                    raise ValueError("The task has no selected vector stores")
                return await retrieve_context(task.vector_stores, str(arguments.get("question", "")), user_id)
            token = AccessToken(
                token="",
                client_id=str(user_id),
                scopes=[],
                subject=user.subject or user.username,
                claims={"roles": [user.role], "username": user.username, "workspace": key},
            )
            reset = auth_context_var.set(AuthenticatedUser(token))
            try:
                return str(await mcp.call_tool(tool_name, arguments))
            finally:
                auth_context_var.reset(reset)

        selected.append(
            StructuredTool.from_function(
                coroutine=bind_tool(binding.name),
                name=tool.name,
                description=tool.description or tool.name,
                args_schema=schema,
                infer_schema=False,
            )
        )
    return selected
