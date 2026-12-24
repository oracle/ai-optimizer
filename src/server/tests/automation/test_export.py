"""AgentSpec export portability and revision behavior."""

from contextlib import asynccontextmanager

import pytest
from pyagentspec.agent import Agent
from pyagentspec.flows.flow import Flow
from pyagentspec.mcp import MCPToolBox, StreamableHTTPTransport
from pyagentspec.serialization import AgentSpecDeserializer

from server.app.agentspec.adapters.litellm import get_litellm_deserialization_plugin
from server.app.automation import export
from server.app.automation.schemas import (
    AgentDefinition,
    DefinitionReference,
    ModelBinding,
    PipelineDefinition,
    PipelineEdge,
    PipelineNode,
    TaskDefinition,
    ToolBinding,
)

A = "aio_agent_" + "a" * 32
T = "aio_task_" + "b" * 32
P = "aio_pipeline_" + "c" * 32


class Pool:
    @asynccontextmanager
    async def acquire(self):
        yield object()


@pytest.fixture
def definitions(monkeypatch):
    agent = AgentDefinition(
        kind="agent",
        role="Assistant",
        instructions="Be helpful",
        default_model=ModelBinding(provider="openai", id="model"),
    )
    task = TaskDefinition(
        kind="task",
        agent=DefinitionReference(definition_id=A, revision=1),
        model=ModelBinding(provider="openai", id="model"),
        instruction_template="Answer {{question}}",
        expected_output="answer",
        input_schema={"type": "object", "properties": {"question": {"type": "string"}}, "required": ["question"]},
        output_schema={"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]},
        tools=(ToolBinding(name="safe_tool", schema_hash="f" * 64),),
    )
    pipeline = PipelineDefinition(
        kind="pipeline",
        input_schema=task.input_schema,
        nodes=(PipelineNode(name="first", task=DefinitionReference(definition_id=T, revision=1)),),
        edges=(PipelineEdge(source="$input", source_output="question", target="first", target_input="question"),),
        outputs={"result": "first.answer"},
    )
    data = {A: ("Agent", "agent", 1, agent), T: ("Task", "task", 1, task), P: ("Pipeline", "pipeline", 1, pipeline)}

    async def lookup(_conn, identifier, revision, **_kwargs):
        assert revision in (None, 1)
        return data[identifier]

    monkeypatch.setattr(export, "require_core_pool", Pool)
    monkeypatch.setattr(export, "_definition_revision", lookup)
    return data


def restore(value):
    import json

    return AgentSpecDeserializer(plugins=[get_litellm_deserialization_plugin()]).from_json(json.dumps(value))


async def test_agent_roundtrip(definitions):
    result = await export.export_definition(A, 1, partial=False, mcp_url="https://example.invalid/mcp/")
    assert result.portable and result.agentspec
    agent = restore(result.agentspec)
    assert isinstance(agent, Agent)
    assert agent.metadata is not None
    assert agent.metadata["ai_optimizer"]["revision"] == 1
    assert "Bearer " not in str(result.agentspec)


async def test_task_reports_and_partial_tool_roundtrip(definitions):
    result = await export.export_definition(T, 1, partial=False, mcp_url="https://example.invalid/mcp/")
    assert not result.portable and result.agentspec is None
    assert any("validation" in item for item in result.unsupported)
    result = await export.export_definition(T, 1, partial=True, mcp_url="https://example.invalid/mcp/")
    agent = restore(result.agentspec)
    assert isinstance(agent, Agent) and agent.inputs and agent.outputs
    assert isinstance(agent.toolboxes[0], MCPToolBox)
    assert isinstance(agent.toolboxes[0].client_transport, StreamableHTTPTransport)
    assert agent.toolboxes[0].tool_filter == ["safe_tool"]
    assert agent.inputs[0].title == "question" and agent.outputs[0].title == "answer"
    assert agent.toolboxes[0].client_transport.sensitive_headers == {}


async def test_pipeline_edges_roundtrip(definitions):
    result = await export.export_definition(P, 1, partial=True, mcp_url="https://example.invalid/mcp/")
    flow = restore(result.agentspec)
    assert isinstance(flow, Flow)
    assert flow.data_flow_connections is not None and flow.outputs is not None
    assert len(flow.data_flow_connections) == 2
    assert flow.outputs[0].title == "result"


async def test_resolved_credentials_are_never_exported(definitions, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(
        export,
        "find_model",
        lambda *args, **kwargs: SimpleNamespace(
            api_key="sensitive-api-key",
            api_base="https://secret:password@example.com/",
            temperature=0.5,
            top_p=None,
            max_tokens=None,
            frequency_penalty=None,
            presence_penalty=None,
        ),
    )
    result = await export.export_definition(A, 1, partial=True, mcp_url="https://example.invalid/mcp/")
    assert result.agentspec and not result.portable
    assert "sensitive-api-key" not in str(result.agentspec)
    assert "password" not in str(result.agentspec)


@pytest.mark.integration
@pytest.mark.db
async def test_export_stored_revision_on_oracle(configure_db_env, monkeypatch):
    from uuid import uuid4

    from server.app.automation import repository
    from server.app.automation.schemas import DefinitionCreate
    from server.app.core.settings import settings
    from server.app.database.config import close_pool
    from server.app.database.registry import init_core_database
    from server.app.database.sql import execute_sql
    from server.app.models.schemas import ModelConfig
    from server.app.runtime.langgraph.loader import LiteLlmAgentSpecLoader
    from server.tests.conftest import make_core_db_config

    del configure_db_env
    pool = await init_core_database(make_core_db_config())
    monkeypatch.setattr(export, "require_core_pool", lambda: pool)
    monkeypatch.setattr(repository, "require_core_pool", lambda: pool)
    monkeypatch.setattr(
        settings,
        "model_configs",
        [ModelConfig(type="ll", provider="openai", id="model", enabled=True, status="available")],
    )
    owner = uuid4()
    async with pool.acquire() as conn:
        await execute_sql(
            conn,
            "INSERT INTO aio_users (user_id, username, auth_source, database_username, role, status) "
            "VALUES (:id, :name, 'DATABASE_END_USER', :name, 'ADMIN', 'ACTIVE')",
            {"id": owner.bytes, "name": "EXP_" + owner.hex[:20].upper()},
        )
        await conn.commit()
    detail = None
    try:
        detail = await repository.create_definition(
            DefinitionCreate(
                name="Export test agent",
                spec=AgentDefinition(
                    kind="agent",
                    role="Worker",
                    instructions="Help",
                    default_model=ModelBinding(provider="openai", id="model"),
                ),
            ),
            owner,
        )
        result = await export.export_definition(
            detail.definition_id, 1, partial=False, mcp_url="https://example.invalid/mcp/"
        )
        assert result.agentspec and result.revision == 1
        agent = restore(result.agentspec)
        assert isinstance(agent, Agent)
        assert LiteLlmAgentSpecLoader().load_component(agent) is not None
    finally:
        async with pool.acquire() as conn:
            if detail:
                await execute_sql(
                    conn, "DELETE FROM aio_definitions WHERE definition_id=:id", {"id": detail.definition_id}
                )
            await execute_sql(conn, "DELETE FROM aio_users WHERE user_id=:id", {"id": owner.bytes})
            await conn.commit()
        await close_pool(pool)


async def test_tool_free_pipeline_custom_loader(definitions, monkeypatch):
    from server.app.core.settings import settings
    from server.app.models.schemas import ModelConfig
    from server.app.runtime.langgraph.loader import LiteLlmAgentSpecLoader

    task_name, kind, revision, task = definitions[T]
    definitions[T] = (task_name, kind, revision, task.model_copy(update={"tools": ()}))
    monkeypatch.setattr(
        settings,
        "model_configs",
        [ModelConfig(type="ll", provider="openai", id="model", enabled=True, status="available")],
    )
    result = await export.export_definition(P, 1, partial=True, mcp_url="https://example.invalid/mcp/")
    assert result.agentspec
    flow = restore(result.agentspec)
    assert isinstance(flow, Flow)
    assert LiteLlmAgentSpecLoader().load_component(flow) is not None


async def test_factory_agent_without_model_requires_partial(definitions):
    name, kind, revision, agent = definitions[A]
    definitions[A] = (name, kind, revision, agent.model_copy(update={"default_model": None}))
    result = await export.export_definition(A, 1, partial=False, mcp_url="https://example.invalid/mcp/")
    assert not result.portable and result.agentspec is None
    result = await export.export_definition(A, 1, partial=True, mcp_url="https://example.invalid/mcp/")
    assert result.agentspec and "placeholder" in result.unsupported[0]
    assert isinstance(restore(result.agentspec), Agent)


async def test_sandbox_command_is_reported_as_unrepresentable(definitions):
    name, kind, revision, task = definitions[T]
    definitions[T] = (
        name,
        kind,
        revision,
        task.model_copy(update={"sandbox_command": ("python3",), "agent": None, "model": None}),
    )
    result = await export.export_definition(T, 1, partial=True, mcp_url="https://example.invalid/mcp/")
    assert result.agentspec is None
    assert any("container command" in issue for issue in result.unsupported)


async def test_pipeline_links_multiple_tasks(definitions):
    name, kind, revision, pipeline = definitions[P]
    definitions[P] = (
        name,
        kind,
        revision,
        pipeline.model_copy(
            update={
                "nodes": (
                    PipelineNode(name="first", task=DefinitionReference(definition_id=T, revision=1)),
                    PipelineNode(name="second", task=DefinitionReference(definition_id=T, revision=1)),
                ),
                "edges": (
                    PipelineEdge(source="$input", source_output="question", target="first", target_input="question"),
                    PipelineEdge(source="first", source_output="answer", target="second", target_input="question"),
                ),
                "outputs": {"result": "second.answer"},
            }
        ),
    )
    result = await export.export_definition(P, 1, partial=True, mcp_url="https://example.invalid/mcp/")
    assert result.agentspec
    flow = restore(result.agentspec)
    assert isinstance(flow, Flow) and flow.data_flow_connections
    assert any(
        edge.source_node.name == "first" and edge.destination_node.name == "second"
        for edge in flow.data_flow_connections
    )
