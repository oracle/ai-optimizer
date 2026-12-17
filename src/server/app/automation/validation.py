"""Live catalog validation for publishable automation definitions."""

import hashlib
import json

from fastmcp import Client

from server.app.agent_memory.lifecycle import get_agent_memory_lifecycle
from server.app.auth.job_principal import JobPrincipal, job_principal
from server.app.core.mcp import mcp
from server.app.core.settings import settings
from server.app.models.litellm_utils import find_model

from . import repository
from .schemas import (
    AgentDefinition,
    DefinitionSpec,
    EvaluationDefinition,
    GuardrailDefinition,
    LlmCorrectnessMetric,
    LlmJudgeGuardrailConfig,
    ModelBinding,
    TaskDefinition,
    ValidationIssue,
    definition_dependencies,
)


def _model_bindings(spec: DefinitionSpec) -> list[tuple[str, ModelBinding]]:
    if isinstance(spec, AgentDefinition) and spec.default_model is not None:
        return [("default_model", spec.default_model)]
    if isinstance(spec, TaskDefinition) and spec.model is not None:
        return [("model", spec.model)]
    if isinstance(spec, GuardrailDefinition) and isinstance(spec.configuration, LlmJudgeGuardrailConfig):
        return [("configuration.model", spec.configuration.model)]
    if isinstance(spec, EvaluationDefinition):
        return [
            (f"metrics.{index}.model", metric.model)
            for index, metric in enumerate(spec.metrics)
            if isinstance(metric, LlmCorrectnessMetric)
        ]
    return []


def _validate_models(spec: DefinitionSpec) -> list[ValidationIssue]:
    issues = []
    for field, binding in _model_bindings(spec):
        model = find_model(binding.provider, binding.id, enabled_only=False, case_insensitive=True)
        if model is None:
            issues.append(ValidationIssue(field=field, message="Selected model does not exist"))
        elif not model.enabled or model.status != "available":
            issues.append(ValidationIssue(field=field, message="Selected model is not enabled and available"))
    return issues


async def _validate_tools(spec: TaskDefinition) -> list[ValidationIssue]:
    if not spec.tools:
        if spec.execution_profile and spec.retry.max_retries and spec.sandbox_retry_safety != "idempotent":
            return [
                ValidationIssue(
                    field="sandbox_retry_safety", message="Declare the sandbox safe before enabling retries"
                )
            ]
        return []
    client = Client(mcp)
    async with client:
        live_tools = await client.list_tools()
    principal = job_principal.get()
    member_names = {tool.model_dump(by_alias=True, mode="json")["name"] for tool in live_tools}
    if principal is not None and principal.role == "admin":
        token = job_principal.set(JobPrincipal(principal.user_id, "member", principal.username, principal.workspace))
        try:
            async with Client(mcp) as member_client:
                member_names = {
                    tool.model_dump(by_alias=True, mode="json")["name"] for tool in await member_client.list_tools()
                }
        finally:
            job_principal.reset(token)
    live_hashes = {}
    for tool in live_tools:
        payload = tool.model_dump(by_alias=True, mode="json")
        canonical = json.dumps(payload.get("inputSchema", {}), separators=(",", ":"), sort_keys=True)
        live_hashes[payload["name"]] = hashlib.sha256(canonical.encode()).hexdigest()
    issues = []
    if spec.retry.max_retries:
        if spec.execution_profile and spec.sandbox_retry_safety != "idempotent":
            issues.append(
                ValidationIssue(
                    field="sandbox_retry_safety", message="Declare the sandbox safe before enabling retries"
                )
            )
        issues.extend(
            ValidationIssue(
                field=f"tools.{index}.retry_safety", message="Declare this tool idempotent before enabling retries"
            )
            for index, tool in enumerate(spec.tools)
            if tool.retry_safety != "idempotent"
        )
    for index, tool in enumerate(spec.tools):
        actual_role = "member" if tool.name in member_names else "admin"
        if tool.name in live_hashes and tool.required_role != actual_role:
            issues.append(
                ValidationIssue(
                    field=f"tools.{index}.required_role", message="Tool role differs from its current policy"
                )
            )
        live_hash = live_hashes.get(tool.name)
        if live_hash is None:
            issues.append(ValidationIssue(field=f"tools.{index}", message="Selected tool does not exist"))
        elif live_hash != tool.schema_hash:
            issues.append(
                ValidationIssue(
                    field=f"tools.{index}",
                    message=f"Selected tool input schema has changed (saved {tool.schema_hash}, current {live_hash})",
                )
            )
    return issues


def _validate_vector_stores(spec: TaskDefinition) -> list[ValidationIssue]:
    databases = {
        database.alias.casefold(): database for database in settings.database_configs if not database.managed_by
    }
    issues = []
    for index, binding in enumerate(spec.vector_stores):
        database = databases.get(binding.database_alias.casefold())
        if database is None:
            issues.append(ValidationIssue(field=f"vector_stores.{index}", message="Database does not exist"))
            continue
        store = next(
            (
                item
                for item in database.vector_stores
                if item.vector_store and item.vector_store.casefold() == binding.vector_store.casefold()
            ),
            None,
        )
        if store is None:
            issues.append(ValidationIssue(field=f"vector_stores.{index}", message="Vector store does not exist"))
        elif not database.usable:
            issues.append(ValidationIssue(field=f"vector_stores.{index}", message="Database is unavailable"))
        elif store.embedding_model is None or store.distance_strategy is None:
            issues.append(
                ValidationIssue(field=f"vector_stores.{index}", message="Vector store metadata is incomplete")
            )
        else:
            identity = store.embedding_model
            model = find_model(identity.provider or "", identity.id or "", model_type="embed", enabled_only=True)
            if model is None or model.status != "available":
                issues.append(
                    ValidationIssue(
                        field=f"vector_stores.{index}", message="Vector store embedding model is unavailable"
                    )
                )
    return issues


def _validate_memory_stores(spec: TaskDefinition) -> list[ValidationIssue]:
    if not spec.agent_memory:
        return []
    try:
        states = {state.config.memory_store_id: state for state in get_agent_memory_lifecycle().stores}
    except RuntimeError:
        states = {}
    issues = []
    for index, binding in enumerate(spec.agent_memory):
        state = states.get(binding.memory_store_id)
        if state is None:
            issues.append(ValidationIssue(field=f"agent_memory.{index}", message="Memory store does not exist"))
        elif not state.available:
            issues.append(
                ValidationIssue(
                    field=f"agent_memory.{index}",
                    message=state.unavailable_reason or "Memory store is unavailable",
                )
            )
    return issues


async def validate_definition(spec: DefinitionSpec) -> tuple[ValidationIssue, ...]:
    """Validate exact definition dependencies and current shared catalogs."""
    issues: list[ValidationIssue] = []
    if definition_dependencies(spec):
        try:
            await repository.validate_dependencies(spec)
        except repository.DefinitionReferenceError as exc:
            issues.append(ValidationIssue(field="dependencies", message=str(exc)))

    issues.extend(_validate_models(spec))
    if not isinstance(spec, TaskDefinition):
        return tuple(issues)
    issues.extend(await _validate_tools(spec))
    issues.extend(_validate_vector_stores(spec))
    issues.extend(_validate_memory_stores(spec))
    return tuple(issues)
