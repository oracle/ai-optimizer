"""Export exact automation revisions as AgentSpec with an explicit portability report."""

import json
import re
from typing import Any

from pyagentspec.agent import Agent
from pyagentspec.flows.edges.controlflowedge import ControlFlowEdge
from pyagentspec.flows.edges.dataflowedge import DataFlowEdge
from pyagentspec.flows.flow import Flow
from pyagentspec.flows.nodes import AgentNode, EndNode, StartNode
from pyagentspec.llms import LlmGenerationConfig
from pyagentspec.mcp import MCPToolBox
from pyagentspec.property import Property
from pyagentspec.serialization import AgentSpecSerializer
from pydantic import BaseModel

from server.app.agentspec.adapters.litellm import LiteLlmConfig, get_litellm_serialization_plugin
from server.app.agentspec.adapters.mcp import build_mcp_transport
from server.app.database.config import require_core_pool
from server.app.models.litellm_utils import find_model, normalize_ollama_provider

from .jobs import _definition_revision
from .schemas import AgentDefinition, ModelBinding, PipelineDefinition, SkillDefinition, TaskDefinition


class ExportResult(BaseModel):
    definition_id: str
    revision: int
    portable: bool
    native: list[str]
    metadata: list[str]
    unsupported: list[str]
    agentspec: dict[str, Any] | None = None


def _properties(schema: dict[str, Any]) -> list[Property]:
    return [Property(title=name, json_schema=value) for name, value in schema.get("properties", {}).items()]


def _safe_model(binding: ModelBinding) -> LiteLlmConfig:
    # Do not resolve configured credentials or connection URLs during export.
    configured = find_model(binding.provider, binding.id, model_type="ll", enabled_only=False, case_insensitive=True)
    provider = normalize_ollama_provider(binding.provider.lower(), "ll")
    values = {}
    for key in ("temperature", "top_p", "max_tokens", "frequency_penalty", "presence_penalty"):
        value = binding.parameters.get(key, getattr(configured, key, None))
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"Invalid numeric model parameter: {key}")
            values[key] = value
    generation = {key: values[key] for key in ("temperature", "top_p") if key in values}
    return LiteLlmConfig(
        name=f"{provider}/{binding.id}",
        provider=provider,
        model_id=binding.id,
        default_generation_parameters=LlmGenerationConfig(**generation) if generation else None,
        max_tokens=values.get("max_tokens"),
        frequency_penalty=values.get("frequency_penalty"),
        presence_penalty=values.get("presence_penalty"),
    )


async def export_definition(  # noqa: PLR0915
    definition_id: str, revision: int | None, *, partial: bool, mcp_url: str, is_admin: bool = False
) -> ExportResult:
    pool = require_core_pool()
    async with pool.acquire() as conn:
        name, kind, revision, spec = await _definition_revision(
            conn, definition_id, revision, require_enabled=not is_admin
        )
        result = ExportResult(
            definition_id=definition_id, revision=revision, portable=True, native=[], metadata=[], unsupported=[]
        )

        def note_model_connection(binding: ModelBinding, label: str) -> None:
            configured = find_model(
                binding.provider, binding.id, model_type="ll", enabled_only=False, case_insensitive=True
            )
            if configured is not None and configured.api_base:
                result.unsupported.append(
                    f"{label}: configure the model's connection endpoint in the consuming environment"
                )

        async def agent_for_task(
            task: TaskDefinition, task_name: str, task_id: str, task_revision: int
        ) -> Agent | None:
            refs = {
                "definition_id": task_id,
                "revision": task_revision,
                "agent": task.agent.model_dump(mode="json") if task.agent else None,
                "skills": [x.model_dump(mode="json") for x in task.skills],
                "guardrails": [x.model_dump(mode="json") for x in task.guardrails],
                "evaluations": [x.model_dump(mode="json") for x in task.evaluations],
                "execution_profile": task.execution_profile.model_dump(mode="json") if task.execution_profile else None,
                "retry": task.retry.model_dump(mode="json"),
                "sandbox_retry_safety": task.sandbox_retry_safety,
                "timeout_seconds": task.timeout_seconds,
            }
            result.metadata.append(f"{task_name}: revision and AI Optimizer policies")
            if task.sandbox_command:
                result.unsupported.append(
                    f"{task_name}: container command execution cannot be exported as an AgentSpec agent"
                )
                return None
            if not task.agent or not task.model:
                result.unsupported.append(f"{task_name}: task requires an agent and model to export")
                return None
            note_model_connection(task.model, task_name)
            _, agent_kind, _, agent = await _definition_revision(
                conn, task.agent.definition_id, task.agent.revision, require_enabled=not is_admin
            )
            if agent_kind != "agent" or not isinstance(agent, AgentDefinition):
                raise ValueError("Task agent revision is invalid")
            prompt = (
                f"Role: {agent.role}\n\nAgent instructions:\n{agent.instructions}\n\n"
                f"Task:\n{task.instruction_template}\n\nExpected output:\n{task.expected_output}\n\n"
                "Return only a JSON object matching this JSON Schema. Do not wrap it in commentary.\n"
                + json.dumps(task.output_schema, ensure_ascii=False, indent=2, sort_keys=True)
            )
            referenced = set(re.findall(r"{{\s*([A-Za-z_][A-Za-z0-9_]*)\s*}}", prompt))
            for field in task.input_schema.get("properties", {}):
                if field not in referenced:
                    prompt += f"\n{field}: {{{{{field}}}}}"
            for ref in task.skills:
                skill_name, _, skill_revision, skill = await _definition_revision(
                    conn, ref.definition_id, ref.revision, require_enabled=not is_admin
                )
                if not isinstance(skill, SkillDefinition):
                    raise ValueError("Task skill revision is invalid")
                prompt += (
                    f"\n\n--- Skill {ref.definition_id} revision {skill_revision} ({skill_name}) ---"
                    f"\n{skill.content}\n--- End skill ---"
                )
                if skill.references:
                    result.unsupported.append(f"{task_name}: skill references require the AI Optimizer resolver")
            result.unsupported.append(
                f"{task_name}: AI Optimizer input/output validation and JSON parsing require its runtime"
            )
            if task.guardrails:
                result.unsupported.append(
                    f"{task_name}: guardrails, including Python guardrails, require the AI Optimizer runtime"
                )
            if task.evaluations:
                result.unsupported.append(f"{task_name}: evaluations require the AI Optimizer runtime")
            if task.execution_profile:
                result.unsupported.append(f"{task_name}: container execution profiles require the AI Optimizer runtime")
            if task.vector_stores or task.agent_memory:
                result.unsupported.append(
                    f"{task_name}: vector store and Agent Memory retrieval require the AI Optimizer runtime"
                )
            if task.retry.max_retries or task.timeout_seconds != 900:
                result.unsupported.append(f"{task_name}: retry and timeout policy require the AI Optimizer runtime")
            boxes = []
            if task.tools:
                transport = build_mcp_transport(mcp_url, None)
                boxes.append(
                    MCPToolBox(
                        name=f"{task_name} tools",
                        client_transport=transport,
                        tool_filter=[tool.name for tool in task.tools],
                        metadata={
                            "ai_optimizer": {
                                "schema_hashes": {tool.name: tool.schema_hash for tool in task.tools},
                                "required_roles": {tool.name: tool.required_role for tool in task.tools},
                                "retry_safety": {tool.name: tool.retry_safety for tool in task.tools},
                            }
                        },
                    )
                )
                result.unsupported.append(
                    f"{task_name}: MCP authentication and saved tool schema enforcement "
                    "must be configured by the consumer"
                )
            result.native.append(f"{task_name}: agent prompt, model, input/output properties and selected tool names")
            return Agent(
                name=task_name,
                llm_config=_safe_model(task.model),
                system_prompt=prompt,
                inputs=_properties(task.input_schema),
                outputs=_properties(task.output_schema),
                toolboxes=boxes,
                human_in_the_loop=False,
                metadata={"ai_optimizer": refs},
            )

        component: Any = None
        if isinstance(spec, AgentDefinition):
            if spec.default_model is None:
                result.unsupported.append("Agent has no default model; configure the placeholder model before use")
            model = spec.default_model or ModelBinding(provider="openai", id="configure-model")
            if spec.default_model:
                note_model_connection(spec.default_model, name)
            component = Agent(
                name=name,
                llm_config=_safe_model(model),
                system_prompt=(
                    f"Role: {spec.role}\n\nInstructions:\n{spec.instructions}\n\nUser request:\n{{{{prompt}}}}"
                ),
                inputs=[Property(title="prompt", json_schema={"type": "string"})],
                outputs=[Property(title="output", json_schema={"type": "string"})],
                human_in_the_loop=False,
                metadata={
                    "ai_optimizer": {
                        "definition_id": definition_id,
                        "revision": revision,
                        "model_placeholder": spec.default_model is None,
                    }
                },
            )
            result.native.append("Agent role, instructions and input/output properties")
            if spec.default_model:
                result.native.append("Model identity and generation parameters")
            result.metadata.append("Definition revision")
        elif isinstance(spec, TaskDefinition):
            component = await agent_for_task(spec, name, definition_id, revision)
        elif isinstance(spec, PipelineDefinition):
            agents = {}
            for node in spec.nodes:
                task_name, _, task_revision, task = await _definition_revision(
                    conn, node.task.definition_id, node.task.revision, require_enabled=not is_admin
                )
                if not isinstance(task, TaskDefinition):
                    raise ValueError("Pipeline task revision is invalid")
                agents[node.name] = await agent_for_task(task, task_name, node.task.definition_id, task_revision)
            if all(agents.values()):
                # A sequential topological order preserves dependency ordering without claiming parallel execution.
                ordered = []
                remaining = {n.name for n in spec.nodes}
                while remaining:
                    ready = sorted(
                        n
                        for n in remaining
                        if all(e.source == "$input" or e.source not in remaining for e in spec.edges if e.target == n)
                    )
                    if not ready:
                        raise ValueError("Pipeline contains a cycle")
                    ordered.extend(ready)
                    remaining.difference_update(ready)
                start = StartNode(name="__aio_start", inputs=_properties(spec.input_schema))
                nodes = {n: AgentNode(name=n, agent=agents[n]) for n in ordered}
                outputs = []
                for output_name, source in spec.outputs.items():
                    node_name, _, prop_name = source.partition(".")
                    prop = next(p for p in (nodes[node_name].outputs or []) if p.title == prop_name)
                    outputs.append(Property(title=output_name, json_schema=prop.json_schema))
                end = EndNode(name="__aio_end", outputs=outputs)
                chain = [start, *nodes.values(), end]
                controls = [
                    ControlFlowEdge(name=f"control_{i}", from_node=a, to_node=b)
                    for i, (a, b) in enumerate(zip(chain, chain[1:]))
                ]
                data = [
                    DataFlowEdge(
                        name=f"input_{i}",
                        source_node=start if e.source == "$input" else nodes[e.source],
                        source_output=e.source_output,
                        destination_node=nodes[e.target],
                        destination_input=e.target_input,
                    )
                    for i, e in enumerate(spec.edges)
                ]
                for i, (out, source) in enumerate(spec.outputs.items()):
                    node, _, prop = source.partition(".")
                    data.append(
                        DataFlowEdge(
                            name=f"output_{i}",
                            source_node=nodes[node],
                            source_output=prop,
                            destination_node=end,
                            destination_input=out,
                        )
                    )
                component = Flow(
                    name=name,
                    start_node=start,
                    nodes=chain,
                    control_flow_connections=controls,
                    data_flow_connections=data,
                    inputs=_properties(spec.input_schema),
                    outputs=outputs,
                    metadata={"ai_optimizer": {"definition_id": definition_id, "revision": revision}},
                )
                result.native.append("Pipeline nodes, dependency ordering, data edges and output mappings")
                result.metadata.append("Pipeline revision")
                result.unsupported.append(
                    "Pipeline parallel execution and job orchestration require the AI Optimizer runtime"
                )
        else:
            result.unsupported.append(f"Definition kind {kind} is not exportable")
        result.portable = not result.unsupported
        if component is not None and (partial or result.portable):
            result.agentspec = json.loads(
                AgentSpecSerializer(plugins=[get_litellm_serialization_plugin()]).to_json(component)
            )
        return result
