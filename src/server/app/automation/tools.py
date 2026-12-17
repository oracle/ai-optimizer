"""Build per-job MCP tools under the submitting user's current authority."""

import hashlib
import json
from uuid import UUID

from langchain_core.tools import StructuredTool

from server.app.auth.job_principal import JobPrincipal, job_principal
from server.app.auth.models import workspace_key
from server.app.auth.repository import get_user_by_id
from server.app.auth.workspace import ensure_workspace
from server.app.automation.telemetry import operation
from server.app.core.mcp import mcp
from server.app.core.settings import resolve_client
from server.app.mcp.proxies.sqlcl import automation_tool_role

from .retrieval import retrieve_context
from .runners.base import execution_identity
from .schemas import TaskDefinition


async def selected_tools(task: TaskDefinition, user_id: UUID) -> list[StructuredTool]:
    """Resolve only named tools and verify their saved input-schema hashes."""
    key = workspace_key(user_id)
    await ensure_workspace(key)
    user = await get_user_by_id(user_id)
    if user is None or user.status != "active":
        raise ValueError("The submitting user is not active")
    reset = job_principal.set(JobPrincipal(user_id, user.role, user.username, key))
    try:
        catalog = {tool.name: tool for tool in await mcp.list_tools()}
    finally:
        job_principal.reset(reset)
    selected = []
    for binding in task.tools:
        if binding.name.startswith("sqlcl_") and resolve_client(key).deep_data_security.enabled:
            raise ValueError("Background jobs cannot reuse an interactive Deep Data Security connection")
        if automation_tool_role(binding.name) == "admin" and user.role != "admin":
            raise ValueError(f"Selected tool {binding.name} requires an administrator")
        tool = catalog.get(binding.name)
        if tool is None:
            raise ValueError(f"Selected tool {binding.name} is unavailable")
        schema = tool.parameters
        digest = hashlib.sha256(json.dumps(schema, separators=(",", ":"), sort_keys=True).encode()).hexdigest()
        if digest != binding.schema_hash:
            raise ValueError(
                f"Selected tool {binding.name} changed its input schema (saved {binding.schema_hash}, current {digest})"
            )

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
            execution = execution_identity.get()
            reset = job_principal.set(
                JobPrincipal(
                    user_id,
                    user.role,
                    user.username,
                    key,
                    execution.job_id if execution else None,
                    execution.step_id if execution else None,
                )
            )
            try:
                return str(await mcp.call_tool(tool_name, arguments))
            finally:
                job_principal.reset(reset)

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
