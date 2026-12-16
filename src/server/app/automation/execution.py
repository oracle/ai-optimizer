"""LLM execution for frozen Milestone 3 automation steps."""

import json
import re
from dataclasses import dataclass
from typing import Any

from jsonschema import Draft202012Validator
from langchain_core.messages import HumanMessage

from server.app.agentspec.agent_llm_only import build_llm_config_from_spec, build_llm_only_agent
from server.app.core.settings import settings
from server.app.models.litellm_utils import LiteLlmModelSpec
from server.app.runtime.common import llm_error_detail
from server.app.runtime.langgraph.adapters.litellm import (
    extract_response_text,
    usage_metadata_to_token_usage,
)
from server.app.runtime.langgraph.loader import load_langgraph_component

from .guardrails import evaluate_guardrails
from .schemas import AgentDefinition, ModelBinding, TaskDefinition

_PLACEHOLDER = re.compile(r"{{\s*([A-Za-z_][A-Za-z0-9_]*)\s*}}")
_MAX_OUTPUT_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class ExecutionResult:
    output: dict[str, Any]
    text: str
    usage: dict[str, Any] | None = None
    guardrails: tuple[dict, ...] = ()


class StepExecutionError(RuntimeError):
    """A categorized, persistence-safe task failure."""

    def __init__(self, category: str, message: str) -> None:
        super().__init__(message)
        self.category = category
        self.guardrails: tuple[dict, ...] = ()


def _model_spec(binding: ModelBinding) -> LiteLlmModelSpec:
    parameters = binding.parameters
    return LiteLlmModelSpec(
        binding.provider,
        binding.id,
        temperature=parameters.get("temperature"),
        top_p=parameters.get("top_p"),
        max_tokens=parameters.get("max_tokens"),
        frequency_penalty=parameters.get("frequency_penalty"),
        presence_penalty=parameters.get("presence_penalty"),
    )


def _render_template(template: str, values: dict[str, Any]) -> str:
    def replace(match: re.Match[str]) -> str:
        value = values[match.group(1)]
        return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)

    return _PLACEHOLDER.sub(replace, template)


async def _invoke_model(binding: ModelBinding, prompt: str) -> tuple[str, dict[str, Any] | None]:
    agent = build_llm_only_agent(
        build_llm_config_from_spec(_model_spec(binding)),
        "Follow the role and instructions provided for this automation job.",
        interactive=False,
    )
    graph = await load_langgraph_component(agent, auth_profile=settings.client_settings.oci.auth_profile)
    state = await graph.ainvoke({"messages": [HumanMessage(content=prompt)]})
    result = state["messages"][-1]
    usage = usage_metadata_to_token_usage(getattr(result, "usage_metadata", None))
    return extract_response_text(result.content), usage.model_dump() if usage is not None else None


def _parse_json_object(text: str) -> dict[str, Any]:
    candidate = text.strip()
    if candidate.startswith("```") and candidate.endswith("```"):
        lines = candidate.splitlines()
        candidate = "\n".join(lines[1:-1]).strip()
    try:
        value = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise StepExecutionError("INVALID_OUTPUT", f"The model did not return valid JSON: {exc.msg}") from None
    if not isinstance(value, dict):
        raise StepExecutionError("INVALID_OUTPUT", "The model output must be a JSON object")
    return value


async def execute_frozen_step(
    snapshot: dict[str, Any],
    node_name: str,
    step_input: dict[str, Any],
) -> ExecutionResult:
    """Execute one direct agent or LLM task from an immutable job snapshot."""
    target = snapshot["target"]
    try:
        if target["kind"] == "agent":
            agent = AgentDefinition.model_validate(target["spec"])
            if agent.default_model is None:
                raise StepExecutionError("CONFIGURATION", "The agent snapshot has no default model")
            prompt = (
                f"Role: {agent.role}\n\nInstructions:\n{agent.instructions}\n\nUser request:\n{step_input['prompt']}"
            )
            resolved_model = ModelBinding.model_validate(target["resolved_model"])
            text, usage = await _invoke_model(resolved_model, prompt)
            if len(text.encode("utf-8")) > _MAX_OUTPUT_BYTES:
                raise StepExecutionError("OUTPUT_TOO_LARGE", "The model output exceeds the 8 MB limit")
            return ExecutionResult(output={"output": text}, text=text, usage=usage)

        task_snapshot = snapshot["tasks"][node_name]
        task = TaskDefinition.model_validate(task_snapshot["spec"])
        checks = evaluate_guardrails(task_snapshot.get("guardrails", []), "input", step_input)
        if any(not check["passed"] for check in checks):
            error = StepExecutionError("GUARDRAIL_REJECTED", "An input guardrail rejected the task input")
            error.guardrails = tuple(checks)
            raise error
        agent = AgentDefinition.model_validate(task_snapshot["agent"]["spec"])
        if task.model is None:
            raise StepExecutionError("CONFIGURATION", "The task snapshot has no model")
        defaults = {
            name: field["default"]
            for name, field in task.input_schema["properties"].items()
            if isinstance(field, dict) and "default" in field
        }
        instruction = _render_template(task.instruction_template, {**defaults, **step_input})
        output_schema = json.dumps(task.output_schema, ensure_ascii=False, indent=2, sort_keys=True)
        prompt = (
            f"Role: {agent.role}\n\nAgent instructions:\n{agent.instructions}\n\n"
            f"Task:\n{instruction}\n\nExpected output:\n{task.expected_output}\n\n"
            "Return only a JSON object matching this JSON Schema. Do not wrap it in commentary.\n"
            f"{output_schema}"
        )
        for skill in task_snapshot.get("skills", []):
            prompt += (
                f"\n\n--- Skill {skill['definition_id']} revision {skill['revision']} "
                f"({skill['name']}) ---\n{skill['content']}\n--- End skill ---"
            )
        resolved_model = ModelBinding.model_validate(task_snapshot["resolved_model"])
        text, usage = await _invoke_model(resolved_model, prompt)
        if len(text.encode("utf-8")) > _MAX_OUTPUT_BYTES:
            raise StepExecutionError("OUTPUT_TOO_LARGE", "The model output exceeds the 8 MB limit")
        output = _parse_json_object(text)
        errors = sorted(
            Draft202012Validator(task.output_schema).iter_errors(output),
            key=lambda error: list(error.path),
        )
        if errors:
            error = errors[0]
            path = ".".join(str(part) for part in error.path)
            location = f"output.{path}" if path else "output"
            raise StepExecutionError("INVALID_OUTPUT", f"{location}: {error.message}")
        checks.extend(evaluate_guardrails(task_snapshot.get("guardrails", []), "output", output))
        if any(not check["passed"] for check in checks):
            error = StepExecutionError("GUARDRAIL_REJECTED", "An output guardrail rejected the task output")
            error.guardrails = tuple(checks)
            raise error
        return ExecutionResult(output=output, text=text, usage=usage, guardrails=tuple(checks))
    except StepExecutionError:
        raise
    except Exception as exc:
        raise StepExecutionError("MODEL_ERROR", llm_error_detail(exc, fallback="The model invocation failed")) from None
