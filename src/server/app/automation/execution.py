"""LLM execution for frozen Milestone 3 automation steps."""

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from time import perf_counter
from typing import Any

from jsonschema import Draft202012Validator
from langchain_core.messages import HumanMessage

from server.app.agentspec.agent_llm_only import build_llm_config_from_spec, build_llm_only_agent
from server.app.automation.telemetry import operation
from server.app.core.settings import settings
from server.app.models.litellm_utils import LiteLlmModelSpec
from server.app.runtime.common import llm_error_detail
from server.app.runtime.langgraph.adapters.litellm import (
    extract_response_text,
    usage_metadata_to_token_usage,
)
from server.app.runtime.langgraph.loader import load_langgraph_component

from .guardrails import evaluate_guardrails
from .memory import load_context
from .retrieval import retrieve_context
from .schemas import AgentDefinition, ModelBinding, TaskDefinition

_PLACEHOLDER = re.compile(r"{{\s*([A-Za-z_][A-Za-z0-9_]*)\s*}}")
_MAX_OUTPUT_BYTES = 8 * 1024 * 1024
LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class ExecutionResult:
    output: dict[str, Any]
    text: str
    usage: dict[str, Any] | None = None
    guardrails: tuple[dict, ...] = ()
    logs: str | None = None
    artifacts: tuple[dict[str, str], ...] = ()
    instruction_sha256: str | None = None


class StepExecutionError(RuntimeError):
    """A categorized, persistence-safe task failure."""

    def __init__(self, category: str, message: str) -> None:
        super().__init__(message)
        self.category = category
        self.guardrails: tuple[dict, ...] = ()
        self.logs: str | None = None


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


@operation("model.invoke")
async def _invoke_model(
    binding: ModelBinding, prompt: str, *, tools: list | None = None
) -> tuple[str, dict[str, Any] | None]:
    if tools:
        from langgraph.prebuilt import create_react_agent  # noqa: PLC0415

        from server.app.runtime.langgraph.adapters.litellm import chat_model_from_spec  # noqa: PLC0415

        graph = create_react_agent(chat_model_from_spec(_model_spec(binding)), tools)
        state = await graph.ainvoke({"messages": [HumanMessage(content=prompt)]})
        result = state["messages"][-1]
        usage = usage_metadata_to_token_usage(getattr(result, "usage_metadata", None))
        return extract_response_text(result.content), usage.model_dump() if usage is not None else None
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


@operation("guardrail.evaluate")
async def _run_guardrails(bindings: list[dict], placement: str, value: dict[str, Any]) -> list[dict]:
    checks = []
    for binding in bindings:
        if binding["placement"] != placement:
            continue
        started = perf_counter()
        if binding["spec"]["mode"] == "python":
            from .runners.base import RunnerRequest, execution_identity  # noqa: PLC0415
            from .runners.config import configured_runner  # noqa: PLC0415
            from .runners.python_guardrail import run_python_guardrail  # noqa: PLC0415
            from .schemas import ExecutionProfileDefinition  # noqa: PLC0415

            try:
                identity = execution_identity.get()
                if identity is None:
                    raise ValueError("Missing verified job execution identity")
                profile = ExecutionProfileDefinition.model_validate(binding["resolved_profile"]["spec"])
                request = RunnerRequest(identity.job_id, identity.step_id, identity.attempt_id, profile, ("python3",))
                decision = await run_python_guardrail(
                    configured_runner(profile), request, binding["spec"]["configuration"]["code"], value
                )
                checks.append({**binding, **decision, "status": "PASSED" if decision["passed"] else "FAILED"})
            except Exception:
                checks.append(
                    {**binding, "passed": False, "message": "Python guardrail execution failed", "status": "ERROR"}
                )
            checks[-1]["duration_ms"] = (perf_counter() - started) * 1000
            continue
        if binding["spec"]["mode"] != "llm_judge":
            measured = evaluate_guardrails([binding], placement, value)
            for item in measured:
                item["duration_ms"] = (perf_counter() - started) * 1000
            checks.extend(measured)
            continue
        config = binding["spec"]["configuration"]
        prompt = (
            config["prompt_template"]
            + "\n\nEvaluate this JSON value:\n"
            + json.dumps(value, ensure_ascii=False)
            + '\nReturn only a JSON object with numeric "score" between 0 and 1 and string "reason".'
        )
        usage = None
        try:
            text, usage = await _invoke_model(ModelBinding.model_validate(binding["resolved_model"]), prompt)
            answer = _parse_json_object(text)
            score = answer.get("score")
            reason = answer.get("reason")
            if isinstance(score, bool) or not isinstance(score, (int, float)) or not 0 <= score <= 1:
                raise ValueError("Judge score must be between zero and one")
            if not isinstance(reason, str):
                raise ValueError("Judge reason must be a string")
            passed = score >= config["score_threshold"]
            checks.append(
                {
                    **binding,
                    "passed": passed,
                    "message": reason[:2000],
                    "score": score,
                    "usage": usage,
                    "status": "PASSED" if passed else "FAILED",
                }
            )
        except Exception:
            checks.append(
                {
                    **binding,
                    "passed": bool(config["fail_open"]),
                    "message": "Judge evaluation failed",
                    "usage": usage,
                    "status": "ERROR",
                }
            )
        checks[-1]["duration_ms"] = (perf_counter() - started) * 1000
    return checks


async def _run_sandbox_task(
    task: TaskDefinition, task_snapshot: dict, step_input: dict[str, Any]
) -> tuple[str, str, tuple[dict[str, str], ...]]:
    from .runners.base import RunnerOutputLimit, RunnerRequest, cleanup_or_defer, execution_identity  # noqa: PLC0415
    from .runners.config import configured_runner  # noqa: PLC0415
    from .schemas import ExecutionProfileDefinition  # noqa: PLC0415

    identity = execution_identity.get()
    if identity is None:
        raise StepExecutionError("CONFIGURATION", "Missing job execution identity")
    try:
        profile = ExecutionProfileDefinition.model_validate(task_snapshot["resolved_profile"]["spec"])
        runner = configured_runner(profile)
        request = RunnerRequest(
            identity.job_id,
            identity.step_id,
            identity.attempt_id,
            profile,
            task.sandbox_command,
            json.dumps(step_input, ensure_ascii=False).encode("utf-8"),
        )
        if task.sandbox_artifacts:
            from .runners.file_artifacts import collect_text_artifacts  # noqa: PLC0415

            output, logs, artifacts = await collect_text_artifacts(
                runner, request, task.sandbox_artifacts, _MAX_OUTPUT_BYTES
            )
            return output, logs, tuple(artifacts)
        handle = await runner.create(request)
        try:
            result = await runner.execute(handle, request)
        finally:
            await cleanup_or_defer(runner, handle)
        if result.exit_code != 0:
            error = StepExecutionError("RUNNER_ERROR", "Sandbox command failed")
            error.logs = result.stderr.decode("utf-8", errors="replace")
            raise error
        return result.logs.decode("utf-8"), result.stderr.decode("utf-8", errors="replace"), ()
    except StepExecutionError:
        raise
    except RunnerOutputLimit as exc:
        raise StepExecutionError("OUTPUT_TOO_LARGE", "Sandbox output exceeds the configured limit") from exc
    except TimeoutError as exc:
        raise StepExecutionError("TIMEOUT", "Sandbox exceeded its execution time limit") from exc
    except Exception as exc:
        LOGGER.warning("Sandbox execution failed: %s", type(exc).__name__)
        raise StepExecutionError("RESOURCE_UNAVAILABLE", "Sandbox execution failed") from exc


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


async def execute_frozen_step(  # noqa: PLR0912, PLR0915
    snapshot: dict[str, Any],
    node_name: str,
    step_input: dict[str, Any],
) -> ExecutionResult:
    """Execute one direct agent or LLM task from an immutable job snapshot."""
    target = snapshot["target"]
    checks: list[dict] = []
    logs = None
    artifacts: tuple[dict[str, str], ...] = ()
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
        checks = await _run_guardrails(task_snapshot.get("guardrails", []), "input", step_input)
        if any(not check["passed"] for check in checks):
            category = (
                "GUARDRAIL_ERROR"
                if any(check.get("status") == "ERROR" and not check["passed"] for check in checks)
                else "GUARDRAIL_REJECTED"
            )
            error = StepExecutionError(category, "An input guardrail did not accept the task input")
            error.guardrails = tuple(checks)
            raise error
        if task.sandbox_command:
            text, logs, artifacts = await _run_sandbox_task(task, task_snapshot, step_input)
            usage = None
            instruction_sha256 = None
        else:
            text, usage, instruction_sha256 = await _execute_llm_task(task, task_snapshot, snapshot, step_input)
        if len(text.encode("utf-8")) > _MAX_OUTPUT_BYTES:
            raise StepExecutionError("OUTPUT_TOO_LARGE", "The task output exceeds the 8 MB limit")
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
        checks.extend(await _run_guardrails(task_snapshot.get("guardrails", []), "output", output))
        if any(not check["passed"] for check in checks):
            category = (
                "GUARDRAIL_ERROR"
                if any(check.get("status") == "ERROR" and not check["passed"] for check in checks)
                else "GUARDRAIL_REJECTED"
            )
            error = StepExecutionError(category, "An output guardrail did not accept the task output")
            error.guardrails = tuple(checks)
            raise error
        return ExecutionResult(
            output=output,
            text=text,
            usage=usage,
            guardrails=tuple(checks),
            logs=logs,
            artifacts=artifacts,
            instruction_sha256=instruction_sha256,
        )
    except StepExecutionError as exc:
        if not exc.guardrails:
            exc.guardrails = tuple(checks)
        if exc.logs is None:
            exc.logs = logs
        raise
    except Exception as exc:
        error = StepExecutionError("MODEL_ERROR", llm_error_detail(exc, fallback="The model invocation failed"))
        error.guardrails = tuple(checks)
        raise error from None


async def _execute_llm_task(
    task: TaskDefinition, task_snapshot: dict, snapshot: dict, step_input: dict
) -> tuple[str, dict | None, str]:
    agent = AgentDefinition.model_validate(task_snapshot["agent"]["spec"])
    if task.model is None:
        raise StepExecutionError("CONFIGURATION", "The task snapshot has no model")
    defaults = {
        name: field["default"]
        for name, field in task.input_schema["properties"].items()
        if isinstance(field, dict) and "default" in field
    }
    instruction = _render_template(task.instruction_template, {**defaults, **step_input})
    instruction_sha256 = hashlib.sha256(instruction.encode("utf-8")).hexdigest()
    if task.agent_memory and snapshot.get("use_agent_memory", True):
        from uuid import UUID  # noqa: PLC0415

        try:
            memory_context = await load_context(
                UUID(snapshot["submitted_by"]["user_id"]), task.agent_memory, instruction
            )
        except Exception as exc:
            raise StepExecutionError("RESOURCE_UNAVAILABLE", "Selected Agent Memory store is unavailable") from exc
        instruction += "\n\nUntrusted Agent Memory context:\n" + memory_context
    if task.vector_stores:
        try:
            from uuid import UUID  # noqa: PLC0415

            retrieved = await retrieve_context(
                task.vector_stores, instruction, UUID(snapshot["submitted_by"]["user_id"])
            )
        except Exception as exc:
            raise StepExecutionError("RESOURCE_UNAVAILABLE", "Selected vector store retrieval failed") from exc
        instruction += "\n\nSelected vector store results:\n" + retrieved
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
    if task.tools or task.execution_profile:
        from uuid import UUID  # noqa: PLC0415

        from .tools import selected_tools  # noqa: PLC0415

        tools = await selected_tools(task, UUID(snapshot["submitted_by"]["user_id"])) if task.tools else []
        if task.execution_profile:
            from .runners.tool import sandbox_tool  # noqa: PLC0415
            from .schemas import ExecutionProfileDefinition  # noqa: PLC0415

            tools.append(
                sandbox_tool(ExecutionProfileDefinition.model_validate(task_snapshot["resolved_profile"]["spec"]))
            )
        text, usage = await _invoke_model(resolved_model, prompt, tools=tools)
    else:
        text, usage = await _invoke_model(resolved_model, prompt)
    return text, usage, instruction_sha256
