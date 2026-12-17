"""Author and inspect versioned automation definitions."""

import json
import re
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import streamlit as st
from streamlit import session_state as state

from client.app.core import helpers
from client.app.core.api import api_delete, api_get, api_get_bytes, api_post, api_put
from client.app.core.auth import is_admin, locked_notice

DEFINITION_KINDS = (
    "agent",
    "task",
    "pipeline",
    "skill",
    "guardrail",
    "evaluation",
    "execution_profile",
)
_PLACEHOLDER = re.compile(r"{{\s*([A-Za-z_][A-Za-z0-9_]*)\s*}}")
_EMPTY_OBJECT_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}


def _json_text(value: Any) -> str:
    return json.dumps(value, indent=2, sort_keys=True)


def _parse_json_object(value: str, field: str) -> dict[str, Any]:
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{field} is not valid JSON: {exc.msg} at line {exc.lineno}") from None
    if not isinstance(parsed, dict):
        raise ValueError(f"{field} must be a JSON object")
    return parsed


def _placeholder_schema_draft(schema: dict[str, Any], template: str) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Return a copy with missing simple placeholders added as required strings."""
    draft = json.loads(json.dumps(schema))
    properties = draft.setdefault("properties", {})
    if not isinstance(properties, dict):
        raise ValueError("Input schema properties must be a JSON object")
    required = draft.setdefault("required", [])
    if not isinstance(required, list):
        raise ValueError("Input schema required must be a JSON array")
    missing = tuple(sorted(set(_PLACEHOLDER.findall(template)) - set(properties)))
    for name in missing:
        properties[name] = {"type": "string"}
        if name not in required:
            required.append(name)
    return draft, missing


def _ref_key(reference: dict[str, Any] | None) -> str | None:
    if not reference:
        return None
    return f"{reference['definition_id']}@{reference['revision']}"


def _parse_ref(value: str | None) -> dict[str, Any] | None:
    if not value:
        return None
    definition_id, revision = value.rsplit("@", 1)
    return {"definition_id": definition_id, "revision": int(revision)}


def _definition_options(
    definitions: list[dict[str, Any]],
    kind: str,
    existing: list[dict[str, Any]] | None = None,
) -> tuple[list[str], dict[str, str]]:
    labels = {
        f"{item['definition_id']}@{item['current_revision']}": f"{item['name']} · r{item['current_revision']}"
        for item in definitions
        if item["kind"] == kind and item.get("enabled") and not item.get("archived")
    }
    for reference in existing or []:
        key = _ref_key(reference)
        if key and key not in labels:
            labels[key] = f"{key} · unavailable or not current"
    return list(labels), labels


def _catalog_options(
    entries: list[dict[str, Any]],
    existing: list[str] | None = None,
    *,
    available_only: bool = True,
) -> tuple[list[str], dict[str, str]]:
    labels = {
        entry["key"]: entry["name"] if entry.get("available") else f"{entry['name']} · unavailable"
        for entry in entries
        if entry.get("available") or not available_only
    }
    for key in existing or []:
        if key and key not in labels:
            labels[key] = f"{key} · unavailable"
    return list(labels), labels


def _model_binding(value: str | None, catalog: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not value:
        return None
    entry = next((item for item in catalog if item["key"] == value), None)
    provider = (entry or {}).get("metadata", {}).get("provider")
    if not provider:
        provider, _, model_id = value.partition("/")
    else:
        model_id = value.removeprefix(f"{provider}/")
    return {"provider": provider, "id": model_id}


def _tool_bindings(
    values: list[str],
    catalog: list[dict[str, Any]],
    existing_hashes: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    by_key = {entry["key"]: entry for entry in catalog}
    existing_hashes = existing_hashes or {}
    return [
        {
            "name": key,
            "schema_hash": by_key.get(key, {}).get("metadata", {}).get("schema_hash") or existing_hashes.get(key, ""),
            "required_role": by_key.get(key, {}).get("metadata", {}).get("required_role", "member"),
        }
        for key in values
    ]


def _changed_tool_contracts(spec: dict[str, Any], catalog: dict[str, Any]) -> tuple[str, ...]:
    live_hashes = {entry["key"]: entry.get("metadata", {}).get("schema_hash") for entry in catalog.get("tools", [])}
    return tuple(
        tool["name"]
        for tool in spec.get("tools", [])
        if live_hashes.get(tool["name"]) and live_hashes[tool["name"]] != tool.get("schema_hash")
    )


def _build_task_spec(values: dict[str, Any], catalog: dict[str, Any]) -> dict[str, Any]:
    input_schema = _parse_json_object(values["input_schema"], "Input schema")
    if values.get("add_placeholders"):
        input_schema, _missing = _placeholder_schema_draft(input_schema, values["instruction_template"])
    spec: dict[str, Any] = {
        "kind": "task",
        "input_schema": input_schema,
        "instruction_template": values["instruction_template"],
        "expected_output": values["expected_output"],
        "output_schema": _parse_json_object(values["output_schema"], "Output schema"),
        "tools": _tool_bindings(
            values.get("tools", []),
            catalog.get("tools", []),
            values.get("tool_hashes"),
        ),
        "skills": [_parse_ref(value) for value in values.get("skills", [])],
        "vector_stores": [
            {
                "database_alias": (entry.get("metadata", {}).get("database_alias") if entry else key.partition("/")[0]),
                "vector_store": (entry.get("metadata", {}).get("vector_store") if entry else key.partition("/")[2]),
            }
            for key in values.get("vector_stores", [])
            if (entry := next((item for item in catalog.get("vector_stores", []) if item["key"] == key), None))
            or "/" in key
        ],
        "agent_memory": [
            {"memory_store_id": key, "access": values.get("memory_access", "read")}
            for key in values.get("memory_stores", [])
        ],
        "guardrails": [
            {"guardrail": _parse_ref(value), "placement": placement}
            for placement in ("input", "output")
            for value in values.get(f"{placement}_guardrails", [])
        ],
        "evaluations": [_parse_ref(value) for value in values.get("evaluations", [])],
        "timeout_seconds": values.get("timeout_seconds", 900),
        "retry": {
            "max_retries": values.get("max_retries", 0),
            "initial_backoff_seconds": values.get("initial_backoff_seconds", 1),
            "max_backoff_seconds": values.get("max_backoff_seconds", 60),
            "retryable_categories": values.get("retryable_categories", []),
        },
    }
    for tool in spec["tools"]:
        if tool["name"] in values.get("idempotent_tools", []):
            tool["retry_safety"] = "idempotent"
    agent = _parse_ref(values.get("agent"))
    if agent:
        spec["agent"] = agent
        spec["model"] = _model_binding(values.get("model"), catalog.get("models", []))
    profile = _parse_ref(values.get("execution_profile"))
    if profile:
        spec["execution_profile"] = profile
        if values.get("sandbox_retry_safe"):
            spec["sandbox_retry_safety"] = "idempotent"
    command = values.get("sandbox_command", "").strip()
    if command:
        try:
            parsed_command = json.loads(command)
        except json.JSONDecodeError as exc:
            raise ValueError("Sandbox command must be a JSON array of arguments") from exc
        if not isinstance(parsed_command, list) or not all(isinstance(item, str) for item in parsed_command):
            raise ValueError("Sandbox command must be a JSON array of arguments")
        spec["sandbox_command"] = parsed_command
    artifacts = values.get("sandbox_artifacts", "")
    if artifacts.strip():
        spec["sandbox_artifacts"] = [line.strip() for line in artifacts.splitlines() if line.strip()]
    return spec


def _normalize_rows(value: Any) -> list[dict[str, Any]]:
    if hasattr(value, "to_dict"):
        return value.to_dict("records")
    return list(value or [])


def _build_pipeline_spec(values: dict[str, Any]) -> dict[str, Any]:
    nodes = [
        {"name": row["name"], "task": _parse_ref(row["task"])}
        for row in _normalize_rows(values.get("nodes"))
        if row.get("name") and row.get("task")
    ]
    edges = [
        {
            "source": row["source"],
            "source_output": row["source_output"],
            "target": row["target"],
            "target_input": row["target_input"],
        }
        for row in _normalize_rows(values.get("edges"))
        if all(row.get(key) for key in ("source", "source_output", "target", "target_input"))
    ]
    return {
        "kind": "pipeline",
        "input_schema": _parse_json_object(values["input_schema"], "Pipeline input schema"),
        "nodes": nodes,
        "edges": edges,
        "outputs": _parse_json_object(values["outputs"], "Pipeline outputs"),
    }


def _error_message(exc: httpx.HTTPStatusError, context: str) -> str:
    detail = helpers.extract_error_detail(exc)
    if isinstance(detail, list) and all(isinstance(item, dict) and "message" in item for item in detail):
        lines = [f"{item.get('field', 'definition')}: {item['message']}" for item in detail]
        return f"{context}:\n\n" + "\n".join(f"- {line}" for line in lines)
    return helpers.format_error(exc, context=context)


def _clear_automation_cache() -> None:
    state.pop("automation_definitions", None)
    state.pop("automation_catalog", None)
    state.pop("automation_detail", None)
    state.pop("automation_jobs", None)


def _load_definitions(force: bool = False) -> list[dict[str, Any]]:
    if force or "automation_definitions" not in state:
        state.automation_definitions = api_get(
            "automation/definitions",
            params={"archived": "true"} if is_admin() else None,
        )
    return state.automation_definitions


def _load_catalog(force: bool = False) -> dict[str, Any]:
    if force or "automation_catalog" not in state:
        state.automation_catalog = api_get("automation/catalog")
    return state.automation_catalog


def _load_detail(definition_id: str, force: bool = False) -> dict[str, Any]:
    cached = state.get("automation_detail") or {}
    if force or cached.get("definition_id") != definition_id:
        state.automation_detail = api_get(f"automation/definitions/{definition_id}")
    return state.automation_detail


def _validate_spec(definition_id: str, spec: dict[str, Any]) -> bool:
    try:
        result = api_post(f"automation/definitions/{definition_id}/validate", json={"spec": spec})
    except httpx.HTTPStatusError as exc:
        st.error(_error_message(exc, "Validation failed"), icon="🚨")
        return False
    if result.get("valid"):
        st.success("Definition is valid.")
        return True
    for issue in result.get("issues", []):
        st.error(f"{issue.get('field', 'definition')}: {issue.get('message', 'Invalid definition')}")
    return False


def _save_definition(
    definition_id: str | None,
    *,
    name: str,
    description: str | None,
    enabled: bool,
    spec: dict[str, Any],
    observed_revision: int | None = None,
) -> bool:
    payload = {"name": name, "description": description or None, "enabled": enabled, "spec": spec}
    try:
        if definition_id is None:
            result = api_post("automation/definitions", json=payload)
        else:
            payload["observed_revision"] = observed_revision
            result = api_put(f"automation/definitions/{definition_id}", json=payload)
    except httpx.HTTPStatusError as exc:
        context = (
            "Concurrent update detected; refresh and review the latest revision"
            if exc.response.status_code == 409
            else "Save failed"
        )
        st.error(_error_message(exc, context), icon="🚨")
        return False
    _clear_automation_cache()
    state.automation_selected_id = result["definition_id"]
    state.pop("automation_definition_picker", None)
    st.toast(f"Definition **{result['name']}** saved as revision {result['current_revision']}.", icon="✅")
    st.rerun()
    return True


def _raw_spec_editor(kind: str, spec: dict[str, Any]) -> dict[str, Any]:
    raw = st.text_area(
        "Specification (JSON)",
        value=_json_text(spec or {"kind": kind}),
        height=420,
        help="The server validates the strict schema before saving.",
    )
    parsed = _parse_json_object(raw, "Specification")
    parsed["kind"] = kind
    return parsed


def _agent_editor(spec: dict[str, Any], catalog: dict[str, Any]) -> dict[str, Any]:
    current_model = spec.get("default_model")
    current_key = f"{current_model['provider']}/{current_model['id']}" if current_model else None
    model_options, model_labels = _catalog_options(catalog.get("models", []), [current_key] if current_key else [])
    role = st.text_input("Role", value=spec.get("role", ""))
    instructions = st.text_area("Instructions", value=spec.get("instructions", ""), height=220)
    model = st.selectbox(
        "Default model",
        options=[None, *model_options],
        index=[None, *model_options].index(current_key) if current_key in model_options else 0,
        format_func=lambda key: "No default" if key is None else model_labels[key],
    )
    result = {"kind": "agent", "role": role, "instructions": instructions}
    if model:
        result["default_model"] = _model_binding(model, catalog.get("models", []))
    return result


def _skill_editor(spec: dict[str, Any]) -> dict[str, Any]:
    content = st.text_area("Skill instructions", value=spec.get("content", ""), height=280)
    references = st.text_area(
        "References (one per line)",
        value="\n".join(spec.get("references", [])),
    )
    return {
        "kind": "skill",
        "content": content,
        "references": [line.strip() for line in references.splitlines() if line.strip()],
    }


def _sandbox_fields(spec: dict[str, Any], definitions: list[dict[str, Any]]) -> tuple[str | None, str, str]:
    current = _ref_key(spec.get("execution_profile"))
    options, labels = _definition_options(
        definitions, "execution_profile", [spec["execution_profile"]] if spec.get("execution_profile") else []
    )
    profile = st.selectbox(
        "Execution profile",
        options=[None, *options],
        index=[None, *options].index(current) if current in options else 0,
        format_func=lambda key: "No sandbox" if key is None else labels[key],
    )
    command = st.text_input(
        "Sandbox command (JSON array)",
        value=json.dumps(spec["sandbox_command"]) if spec.get("sandbox_command") else "",
        help="For a sandbox task, provide an executable and arguments. Input is JSON on standard input.",
    )
    artifacts = st.text_area(
        "Sandbox text artifacts (one relative path per line)", value="\n".join(spec.get("sandbox_artifacts", []))
    )
    return profile, command, artifacts


def _task_editor(spec: dict[str, Any], definitions: list[dict[str, Any]], catalog: dict[str, Any]) -> dict[str, Any]:  # noqa: PLR0915
    agent_options, agent_labels = _definition_options(
        definitions, "agent", [spec["agent"]] if spec.get("agent") else []
    )
    current_agent = _ref_key(spec.get("agent"))
    agent = st.selectbox(
        "Agent",
        options=[None, *agent_options],
        index=[None, *agent_options].index(current_agent) if current_agent in agent_options else 0,
        format_func=lambda key: "Deterministic task (no agent)" if key is None else agent_labels[key],
    )

    current_model = spec.get("model")
    current_model_key = f"{current_model['provider']}/{current_model['id']}" if current_model else None
    model_options, model_labels = _catalog_options(
        catalog.get("models", []), [current_model_key] if current_model_key else []
    )
    model = st.selectbox(
        "Model",
        options=[None, *model_options],
        index=[None, *model_options].index(current_model_key) if current_model_key in model_options else 0,
        format_func=lambda key: "Select a model" if key is None else model_labels[key],
        disabled=agent is None,
    )

    input_schema = st.text_area(
        "Input schema (JSON Schema)", value=_json_text(spec.get("input_schema", _EMPTY_OBJECT_SCHEMA)), height=220
    )
    if st.checkbox("Add an input field"):
        field_name = st.text_input("Field name")
        field_type = st.selectbox("Field type", ["string", "integer", "number", "boolean", "object", "array"])
        field_required = st.checkbox("Required field", value=True)
        if field_name:
            draft = _parse_json_object(input_schema, "Input schema")
            properties = draft.setdefault("properties", {})
            if not isinstance(properties, dict):
                raise ValueError("Input schema properties must be a JSON object")
            properties[field_name] = {"type": field_type}
            if field_type == "array":
                properties[field_name]["items"] = {}
            required_fields = draft.setdefault("required", [])
            if field_required and field_name not in required_fields:
                required_fields.append(field_name)
            input_schema = _json_text(draft)
    instruction_template = (
        st.text_area("Instruction template", value=spec.get("instruction_template", ""), height=160) or ""
    )
    expected_output = st.text_area("Expected output", value=spec.get("expected_output", ""), height=100)
    output_schema = st.text_area(
        "Output schema (JSON Schema)", value=_json_text(spec.get("output_schema", _EMPTY_OBJECT_SCHEMA)), height=220
    )
    if st.checkbox("Add an output field"):
        field_name = st.text_input("Output field name")
        field_type = st.selectbox("Output field type", ["string", "integer", "number", "boolean", "object", "array"])
        field_required = st.checkbox("Required output field", value=True)
        if field_name:
            draft = _parse_json_object(output_schema, "Output schema")
            properties = draft.setdefault("properties", {})
            if not isinstance(properties, dict):
                raise ValueError("Output schema properties must be a JSON object")
            properties[field_name] = {"type": field_type}
            if field_type == "array":
                properties[field_name]["items"] = {}
            required_fields = draft.setdefault("required", [])
            if field_required and field_name not in required_fields:
                required_fields.append(field_name)
            output_schema = _json_text(draft)
    parsed_input = _parse_json_object(input_schema, "Input schema")
    _draft, missing = _placeholder_schema_draft(parsed_input, instruction_template)
    add_placeholders = False
    if missing:
        st.warning("Template fields missing from the input schema: " + ", ".join(missing))
        add_placeholders = st.checkbox("Add these fields as required strings when saving")
    preview = _PLACEHOLDER.sub(lambda match: f"<{match.group(1)}>", instruction_template)
    st.caption("Compiled prompt preview")
    st.code(preview or "No instruction template", wrap_lines=True)

    current_tools = [tool["name"] for tool in spec.get("tools", [])]
    changed_tools = _changed_tool_contracts(spec, catalog)
    if changed_tools:
        st.warning(
            "Tool input contracts changed since this revision was saved: "
            + ", ".join(changed_tools)
            + ". Saving this form adopts the current contracts."
        )
    tool_options, tool_labels = _catalog_options(catalog.get("tools", []), current_tools)
    tools = st.multiselect(
        "Allowed tools",
        options=tool_options,
        default=current_tools,
        format_func=lambda key: tool_labels[key],
    )
    idempotent_tools = st.multiselect(
        "Tools safe to retry",
        options=tools,
        default=[
            item["name"]
            for item in spec.get("tools", [])
            if item.get("retry_safety") == "idempotent" and item["name"] in tools
        ],
        help="Select only tools whose operations are safe to repeat after an uncertain result.",
    )

    skill_options, skill_labels = _definition_options(definitions, "skill", spec.get("skills", []))
    skills = st.multiselect(
        "Skills",
        options=skill_options,
        default=[key for item in spec.get("skills", []) if (key := _ref_key(item))],
        format_func=lambda key: skill_labels[key],
    )
    vector_current = [f"{item['database_alias']}/{item['vector_store']}" for item in spec.get("vector_stores", [])]
    vector_options, vector_labels = _catalog_options(catalog.get("vector_stores", []), vector_current)
    vector_stores = st.multiselect(
        "RAG vector stores",
        options=vector_options,
        default=vector_current,
        format_func=lambda key: vector_labels[key],
    )
    memory_current = [item["memory_store_id"] for item in spec.get("agent_memory", [])]
    memory_options, memory_labels = _catalog_options(catalog.get("memory_stores", []), memory_current)
    memory_stores = st.multiselect(
        "Agent Memory stores",
        options=memory_options,
        default=memory_current,
        format_func=lambda key: memory_labels[key],
    )
    memory_access = st.selectbox(
        "Agent Memory access",
        options=("read", "append", "read_write"),
        index=("read", "append", "read_write").index(
            spec.get("agent_memory", [{}])[0].get("access", "read") if spec.get("agent_memory") else "read"
        ),
        disabled=not memory_stores,
    )

    guardrails = spec.get("guardrails", [])
    guardrail_refs = [item["guardrail"] for item in guardrails]
    guardrail_options, guardrail_labels = _definition_options(definitions, "guardrail", guardrail_refs)
    input_guardrails = st.multiselect(
        "Input guardrails",
        options=guardrail_options,
        default=[_ref_key(item["guardrail"]) for item in guardrails if item["placement"] == "input"],
        format_func=lambda key: guardrail_labels[key],
    )
    output_guardrails = st.multiselect(
        "Output guardrails",
        options=guardrail_options,
        default=[_ref_key(item["guardrail"]) for item in guardrails if item["placement"] == "output"],
        format_func=lambda key: guardrail_labels[key],
    )
    evaluation_options, evaluation_labels = _definition_options(definitions, "evaluation", spec.get("evaluations", []))
    evaluations = st.multiselect(
        "Evaluations",
        options=evaluation_options,
        default=[key for item in spec.get("evaluations", []) if (key := _ref_key(item))],
        format_func=lambda key: evaluation_labels[key],
    )
    execution_profile, sandbox_command, sandbox_artifacts = _sandbox_fields(spec, definitions)
    sandbox_retry_safe = st.checkbox(
        "Sandbox operations are safe to retry",
        value=spec.get("sandbox_retry_safety") == "idempotent",
        disabled=not execution_profile,
    )
    timeout_seconds = st.number_input(
        "Timeout (seconds)", min_value=1, max_value=86_400, value=spec.get("timeout_seconds", 900)
    )
    max_retries = st.number_input(
        "Maximum retries", min_value=0, max_value=10, value=spec.get("retry", {}).get("max_retries", 0)
    )
    initial_backoff_seconds = st.number_input(
        "Initial retry backoff (seconds)",
        min_value=0.0,
        max_value=3600.0,
        value=float(spec.get("retry", {}).get("initial_backoff_seconds", 1)),
    )
    max_backoff_seconds = st.number_input(
        "Maximum retry backoff (seconds)",
        min_value=0.0,
        max_value=86_400.0,
        value=float(spec.get("retry", {}).get("max_backoff_seconds", 60)),
    )
    retryable_categories_text = st.text_input(
        "Retryable failure categories (comma separated)",
        value=", ".join(spec.get("retry", {}).get("retryable_categories", [])),
    )
    return _build_task_spec(
        {
            "agent": agent,
            "model": model,
            "input_schema": input_schema,
            "instruction_template": instruction_template,
            "expected_output": expected_output,
            "output_schema": output_schema,
            "add_placeholders": add_placeholders,
            "tools": tools,
            "idempotent_tools": idempotent_tools,
            "tool_hashes": {tool["name"]: tool["schema_hash"] for tool in spec.get("tools", [])},
            "skills": skills,
            "vector_stores": vector_stores,
            "memory_stores": memory_stores,
            "memory_access": memory_access,
            "input_guardrails": input_guardrails,
            "output_guardrails": output_guardrails,
            "evaluations": evaluations,
            "execution_profile": execution_profile,
            "sandbox_command": sandbox_command,
            "sandbox_artifacts": sandbox_artifacts,
            "sandbox_retry_safe": sandbox_retry_safe,
            "timeout_seconds": timeout_seconds,
            "max_retries": max_retries,
            "initial_backoff_seconds": initial_backoff_seconds,
            "max_backoff_seconds": max_backoff_seconds,
            "retryable_categories": [value.strip() for value in retryable_categories_text.split(",") if value.strip()],
        },
        catalog,
    )


def _pipeline_editor(spec: dict[str, Any], definitions: list[dict[str, Any]]) -> dict[str, Any]:
    existing_nodes = spec.get("nodes", [])
    task_options, task_labels = _definition_options(definitions, "task", [node["task"] for node in existing_nodes])
    for definition in definitions:
        if definition["kind"] != "task" or not definition.get("enabled") or definition.get("archived"):
            continue
        try:
            revisions = api_get(f"automation/definitions/{definition['definition_id']}/revisions")
        except httpx.HTTPError:
            continue
        for revision in revisions:
            key = f"{definition['definition_id']}@{revision['revision']}"
            if key not in task_labels:
                task_options.append(key)
                task_labels[key] = f"{definition['name']} · r{revision['revision']}"
    input_schema = st.text_area(
        "Pipeline input schema",
        value=_json_text(spec.get("input_schema", _EMPTY_OBJECT_SCHEMA)),
        height=220,
    )
    node_rows = [{"name": node["name"], "task": _ref_key(node["task"])} for node in existing_nodes] or [
        {"name": "step_1", "task": task_options[0] if task_options else ""}
    ]
    nodes = st.data_editor(
        node_rows,
        num_rows="dynamic",
        hide_index=True,
        column_config={
            "name": st.column_config.TextColumn("Node name", required=True),
            "task": st.column_config.SelectboxColumn(
                "Pinned task revision",
                options=task_options,
                required=True,
                help="Selections pin the displayed task revision.",
            ),
        },
        key="automation_pipeline_nodes",
    )
    edge_rows = spec.get("edges", [])
    edges = st.data_editor(
        edge_rows,
        num_rows="dynamic",
        hide_index=True,
        column_config={
            "source": st.column_config.TextColumn("Source node", required=True),
            "source_output": st.column_config.TextColumn("Source output", required=True),
            "target": st.column_config.TextColumn("Target node", required=True),
            "target_input": st.column_config.TextColumn("Target input", required=True),
        },
        key="automation_pipeline_edges",
    )
    st.caption("Use `$input` as the source node to map a declared pipeline input into a task input.")
    st.caption("Exact output-to-input mappings")
    st.dataframe(edges, hide_index=True, use_container_width=True)
    outputs = st.text_area(
        "Pipeline outputs (JSON object mapping output names to node.output)",
        value=_json_text(spec.get("outputs", {"result": "step_1.result"})),
        height=140,
    )
    return _build_pipeline_spec({"input_schema": input_schema, "nodes": nodes, "edges": edges, "outputs": outputs})


def _render_history(definition_id: str) -> None:
    revisions = api_get(f"automation/definitions/{definition_id}/revisions")
    for revision in revisions:
        with st.expander(f"Revision {revision['revision']} · {revision['created']}"):
            st.code(_json_text(revision["spec"]), language="json")
            dependencies = api_get(
                f"automation/definitions/{definition_id}/revisions/{revision['revision']}/dependencies"
            )
            if dependencies:
                st.dataframe(dependencies, hide_index=True, use_container_width=True)
            else:
                st.caption("This revision has no definition dependencies.")


def _render_admin_actions(detail: dict[str, Any]) -> None:
    definition_id = detail["definition_id"]
    with st.expander("Clone or archive"):
        with st.form(f"clone-{definition_id}"):
            clone_name = st.text_input("Clone name", value=f"Copy of {detail['name']}")
            if st.form_submit_button("Clone"):
                try:
                    clone = api_post(f"automation/definitions/{definition_id}/clone", json={"name": clone_name})
                except httpx.HTTPStatusError as exc:
                    st.error(_error_message(exc, "Clone failed"), icon="🚨")
                else:
                    _clear_automation_cache()
                    state.automation_selected_id = clone["definition_id"]
                    state.pop("automation_definition_picker", None)
                    st.rerun()
        if st.button("Archive", type="secondary", disabled=detail.get("archived", False)):
            try:
                api_post(f"automation/definitions/{definition_id}/archive")
            except httpx.HTTPStatusError as exc:
                st.error(_error_message(exc, "Archive failed"), icon="🚨")
            else:
                _clear_automation_cache()
                state.pop("automation_selected_id", None)
                state.pop("automation_definition_picker", None)
                st.rerun()


def _render_editor(
    kind: str,
    detail: dict[str, Any] | None,
    definitions: list[dict[str, Any]],
    catalog: dict[str, Any],
) -> None:
    spec = detail["revision"]["spec"] if detail else {"kind": kind}
    definition_id = detail["definition_id"] if detail else None
    with st.form(f"automation-editor-{definition_id or kind}"):
        name = st.text_input("Name", value=detail["name"] if detail else "")
        description = st.text_area("Description", value=(detail or {}).get("description") or "", height=90)
        enabled = st.checkbox("Enabled", value=(detail or {}).get("enabled", True))
        try:
            if kind == "agent":
                edited_spec = _agent_editor(spec, catalog)
            elif kind == "task":
                edited_spec = _task_editor(spec, definitions, catalog)
            elif kind == "pipeline":
                edited_spec = _pipeline_editor(spec, definitions)
            elif kind == "skill":
                edited_spec = _skill_editor(spec)
            else:
                edited_spec = _raw_spec_editor(kind, spec)
        except ValueError as exc:
            st.error(str(exc))
            edited_spec = None
        validate = st.form_submit_button("Validate", disabled=edited_spec is None)
        save = st.form_submit_button(
            "Save new revision" if detail else "Create", type="primary", disabled=edited_spec is None
        )
    if validate and edited_spec is not None:
        _validate_spec(definition_id or "draft", edited_spec)
    if save and edited_spec is not None:
        _save_definition(
            definition_id,
            name=name,
            description=description,
            enabled=enabled,
            spec=edited_spec,
            observed_revision=detail["current_revision"] if detail else None,
        )


def _render_definitions() -> None:  # noqa: PLR0912, PLR0915
    try:
        definitions = _load_definitions()
        catalog = _load_catalog()
    except httpx.HTTPError as exc:
        st.error(helpers.format_error(exc, context="Could not load automation definitions"), icon="🚨")
        return

    toolbar, _space = st.columns([0.25, 0.75])
    if toolbar.button("Refresh"):
        _clear_automation_cache()
        st.rerun()
    kind = st.selectbox(
        "Definition type",
        options=DEFINITION_KINDS,
        format_func=lambda value: value.replace("_", " ").title(),
        key="automation_kind",
    )
    matching = [item for item in definitions if item["kind"] == kind]
    choices = [None, *[item["definition_id"] for item in matching]]
    labels = {item["definition_id"]: f"{item['name']} · r{item['current_revision']}" for item in matching}
    current = state.get("automation_selected_id")
    if current not in choices:
        current = None
    selected_id = st.selectbox(
        "Definition",
        choices,
        index=choices.index(current),
        format_func=lambda value: f"New {kind.replace('_', ' ')}" if value is None else labels[value],
        key="automation_definition_picker",
    )
    state.automation_selected_id = selected_id
    try:
        detail = _load_detail(selected_id) if selected_id else None
    except httpx.HTTPError as exc:
        st.error(helpers.format_error(exc, context="Could not load definition"), icon="🚨")
        return

    if detail:
        status = "Archived" if detail["archived"] else "Enabled" if detail["enabled"] else "Disabled"
        st.caption(f"{detail['definition_id']} · Revision {detail['current_revision']} · {status}")
    definition_tab, history_tab = st.tabs(["Definition", "Revisions and dependencies"])
    with definition_tab:
        if is_admin():
            _render_editor(kind, detail, definitions, catalog)
            if detail:
                _render_admin_actions(detail)
        elif detail:
            locked_notice()
            st.subheader(detail["name"])
            if detail.get("description"):
                st.write(detail["description"])
            st.code(_json_text(detail["revision"]["spec"]), language="json")
        else:
            locked_notice()
            st.info("Select an enabled definition to inspect it.")
    with history_tab:
        if detail:
            try:
                _render_history(detail["definition_id"])
            except httpx.HTTPError as exc:
                st.error(helpers.format_error(exc, context="Could not load revision history"), icon="🚨")
            if detail["kind"] in {"agent", "task", "pipeline"}:
                st.subheader("Export AgentSpec")
                revision = st.number_input(
                    "Revision to export",
                    min_value=1,
                    max_value=detail["current_revision"],
                    value=detail["current_revision"],
                    key="automation_export_revision",
                )
                mcp_url = st.text_input(
                    "MCP server URL for exported tools",
                    value="https://example.invalid/mcp/",
                    key="automation_export_mcp_url",
                )
                partial = st.checkbox("Allow partial export", key="automation_export_partial")
                if st.button("Prepare export", key="automation_export_prepare"):
                    try:
                        state.automation_export_result = api_post(
                            f"automation/definitions/{detail['definition_id']}/export",
                            json={"revision": revision, "partial": partial, "mcp_url": mcp_url},
                        )
                    except httpx.HTTPError as exc:
                        st.error(helpers.format_error(exc, context="Could not export definition"), icon="🚨")
                result = state.get("automation_export_result")
                if result and result["definition_id"] == detail["definition_id"]:
                    st.json({key: result[key] for key in ("portable", "native", "metadata", "unsupported")})
                    if result.get("agentspec"):
                        st.download_button(
                            "Download AgentSpec JSON",
                            _json_text(result["agentspec"]),
                            file_name=f"{detail['definition_id']}-r{result['revision']}.json",
                            mime="application/json",
                        )
        else:
            st.info("Save or select a definition to inspect its revisions.")


def _job_targets(definitions: list[dict[str, Any]]) -> tuple[list[str], dict[str, str]]:
    available = [
        item
        for item in definitions
        if item["kind"] in {"agent", "task", "pipeline"} and item.get("enabled") and not item.get("archived")
    ]
    return (
        [item["definition_id"] for item in available],
        {item["definition_id"]: f"{item['name']} · {item['kind']} · r{item['current_revision']}" for item in available},
    )


def _render_job_submit() -> None:  # noqa: PLR0912, PLR0915
    try:
        definitions = _load_definitions()
    except httpx.HTTPError as exc:
        st.error(helpers.format_error(exc, context="Could not load job targets"), icon="🚨")
        return
    options, labels = _job_targets(definitions)
    if not options:
        st.info("Create and enable an agent, LLM task, or pipeline before submitting a job.")
        return
    target = st.selectbox("Agent, task, or pipeline", options, format_func=lambda value: labels[value])
    selected = next(item for item in definitions if item["definition_id"] == target)
    try:
        revisions = api_get(f"automation/definitions/{target}/revisions")
    except httpx.HTTPError as exc:
        st.error(helpers.format_error(exc, context="Could not load target revisions"), icon="🚨")
        return
    if not revisions:
        st.info("This definition has no available revisions.")
        return
    revision_numbers = [item["revision"] for item in revisions]
    revision = st.selectbox("Revision", revision_numbers, index=revision_numbers.index(selected["current_revision"]))
    default_input = {"prompt": ""} if selected["kind"] == "agent" else {}
    form_input = None
    raw_input = "{}"
    use_fields = st.checkbox("Use input fields", value=True)
    if use_fields:
        try:
            spec = next(item["spec"] for item in revisions if item["revision"] == revision)
            schema = (
                {"properties": {"prompt": {"type": "string"}}, "required": ["prompt"]}
                if selected["kind"] == "agent"
                else spec.get("input_schema", {})
            )
            form_input = {}
            required = set(schema.get("required", []))
            for name, field in schema.get("properties", {}).items():
                if name not in required and not st.checkbox(f"Include {name}", key=f"job-include-{target}-{name}"):
                    continue
                kind = field.get("type")
                key = f"job-input-{target}-{name}"
                if kind == "boolean":
                    form_input[name] = st.checkbox(name, value=bool(field.get("default", False)), key=key)
                elif kind in {"integer", "number"}:
                    default = field.get("default", 0 if kind == "integer" else 0.0)
                    form_input[name] = st.number_input(name, value=default, key=key)
                elif kind == "string":
                    form_input[name] = st.text_input(name, value=field.get("default", ""), key=key)
                else:
                    encoded = st.text_area(f"{name} (JSON)", value=json.dumps(field.get("default", None)), key=key)
                    form_input[name] = json.loads(encoded)
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            st.error(f"Could not render input fields: {exc}")
            form_input = None
    else:
        raw_input = st.text_area("Input (JSON)", value=_json_text(default_input), height=220)
    notify_states = st.multiselect("Notify when this job", ("SUCCEEDED", "FAILED", "CANCELLED"))
    use_agent_memory = st.checkbox("Use selected Agent Memory stores", value=True)
    if st.button("Submit Job", type="primary", disabled=use_fields and form_input is None):
        try:
            job_input = form_input if form_input is not None else _parse_json_object(raw_input, "Job input")
            job = api_post(
                "automation/jobs",
                json={
                    "target_definition_id": target,
                    "target_revision": revision,
                    "input": job_input,
                    "notify_states": notify_states,
                    "use_agent_memory": use_agent_memory,
                },
            )
        except ValueError as exc:
            st.error(str(exc))
            return
        except httpx.HTTPStatusError as exc:
            st.error(_error_message(exc, "Job submission failed"), icon="🚨")
            return
        state.pop("automation_jobs", None)
        state.automation_selected_job = job["job_id"]
        st.success(f"Job {job['job_id']} was queued.")


def _load_jobs(force: bool = False, *, include_all: bool = False, offset: int = 0) -> dict[str, Any]:
    if (
        force
        or "automation_jobs" not in state
        or state.get("automation_jobs_all") != include_all
        or state.get("automation_jobs_offset") != offset
    ):
        state.automation_jobs = api_get("automation/jobs", params={"include_all": include_all, "offset": offset})
        state.automation_jobs_all = include_all
        state.automation_jobs_offset = offset
    return state.automation_jobs


@st.fragment(run_every=5)
def _render_job_history() -> None:
    include_all = st.checkbox("Show jobs from all users", value=False) if is_admin() else False
    page = st.number_input("Jobs page", min_value=1, value=1, step=1, key="automation_jobs_page")
    refresh, _space = st.columns([0.25, 0.75])
    if refresh.button("Refresh jobs"):
        state.pop("automation_jobs", None)
        st.rerun()
    try:
        result = _load_jobs(force=True, include_all=include_all, offset=(page - 1) * 100)
    except httpx.HTTPError as exc:
        st.error(helpers.format_error(exc, context="Could not load jobs"), icon="🚨")
        return
    workers = result["workers"]
    if workers["available"]:
        st.caption(
            f"{workers['ready_workers']} worker(s) ready · "
            f"{workers['active_tasks']} of {workers['capacity']} slots active"
        )
    else:
        st.warning("No automation worker has reported ready recently. Queued jobs will remain durable in Oracle.")
    if workers.get("exception_messages"):
        st.error(
            f"Oracle reports {workers['exception_messages']} automation message(s) in retry-expired or "
            "exception state. Inspect the TXEventQ exception queue before removing them."
        )
    jobs = result["jobs"]
    if not jobs:
        st.info("No jobs have been submitted.")
        return
    labels = {
        item["job_id"]: (
            f"{item['created']} · {item['status']} · {item['target_kind']} · {item['job_id']}"
            + (f" · user {item['submitted_by_user_id']}" if include_all else "")
        )
        for item in jobs
    }
    selected = state.get("automation_selected_job")
    if selected not in labels:
        selected = jobs[0]["job_id"]
    job_id = st.selectbox(
        "Job",
        list(labels),
        index=list(labels).index(selected),
        format_func=lambda value: labels[value],
        key="automation_job_picker",
    )
    if job_id is None:  # Streamlit's selectbox type includes None for an empty option sequence.
        return
    state.automation_selected_job = job_id
    _render_job_detail(job_id)


def _render_job_detail(job_id: str, *, key_suffix: str = "") -> None:  # noqa: PLR0915
    page = st.number_input(
        "Step, attempt, and evaluation page", min_value=1, value=1, step=1, key=f"job-detail-page-{job_id}{key_suffix}"
    )
    offset = (page - 1) * 200
    event_after = st.number_input(
        "Events after sequence", min_value=0, value=0, step=1, key=f"job-event-cursor-{job_id}{key_suffix}"
    )
    artifact_page = st.number_input(
        "Artifact page", min_value=1, value=1, step=1, key=f"job-artifact-page-{job_id}{key_suffix}"
    )
    try:
        detail = api_get(
            f"automation/jobs/{job_id}",
            params={"steps_offset": offset, "attempts_offset": offset, "evaluations_offset": offset},
        )
        events = api_get(f"automation/jobs/{job_id}/events", params={"after": event_after})
        artifacts = api_get(f"automation/jobs/{job_id}/artifacts", params={"offset": (artifact_page - 1) * 200})
    except httpx.HTTPError as exc:
        st.error(helpers.format_error(exc, context="Could not load job detail"), icon="🚨")
        return
    st.subheader(f"{detail['target_kind'].title()} job · {detail['status']}")
    st.json({"input": detail["input"], "output": detail.get("output"), "error": detail.get("error")})
    action_one, action_two, action_three = st.columns(3)
    if detail["status"] not in {"SUCCEEDED", "FAILED", "CANCELLED"} and action_one.button(
        "Cancel", key=f"cancel-job{key_suffix}"
    ):
        try:
            api_post(f"automation/jobs/{job_id}/cancel")
        except httpx.HTTPStatusError as exc:
            st.error(_error_message(exc, "Cancellation failed"), icon="🚨")
        else:
            state.pop("automation_jobs", None)
            st.rerun()
    rerun_pinned = action_two.button("Rerun saved revision", key=f"rerun-pinned{key_suffix}")
    rerun_current = action_three.button("Rerun current revision", key=f"rerun-current{key_suffix}")
    if rerun_pinned or rerun_current:
        try:
            rerun = api_post(f"automation/jobs/{job_id}/rerun", params={"use_current_revision": rerun_current})
        except httpx.HTTPStatusError as exc:
            st.error(_error_message(exc, "Rerun failed"), icon="🚨")
        else:
            state.pop("automation_jobs", None)
            state.automation_selected_job = rerun["job_id"]
            state.pop("automation_job_picker", None)
            st.rerun()
    st.markdown("#### Steps")
    st.dataframe(detail["steps"], width="stretch", hide_index=True)
    with st.expander("Attempts and model usage"):
        st.dataframe(detail.get("attempts", []), width="stretch", hide_index=True)

    def with_expiry(items: list[dict[str, Any]], days: int) -> list[dict[str, Any]]:
        if not days:
            return items
        return [
            {
                **item,
                "eligible_for_removal_after": (
                    datetime.fromisoformat(item["created"]) + timedelta(days=days)
                ).isoformat(),
            }
            for item in items
        ]

    with st.expander("Events"):
        st.dataframe(with_expiry(events, detail.get("event_retention_days", 0)), width="stretch", hide_index=True)
    evaluations = detail.get("evaluations", [])
    if evaluations:
        with st.expander("Evaluations", expanded=True):
            for evaluation in evaluations:
                st.json(evaluation)
    with st.expander("Artifacts"):
        st.dataframe(with_expiry(artifacts, detail.get("artifact_retention_days", 0)), width="stretch", hide_index=True)
        for artifact in artifacts:
            artifact_key = f"automation_artifact_data_{artifact['artifact_id']}"
            if st.button(f"Load {artifact['name']}", key=f"artifact-{artifact['artifact_id']}{key_suffix}"):
                try:
                    state[artifact_key] = api_get_bytes(f"automation/artifacts/{artifact['artifact_id']}")
                except httpx.HTTPError as exc:
                    st.error(helpers.format_error(exc, context="Could not load artifact"))
            if artifact_key in state:
                st.download_button(
                    "Download",
                    state[artifact_key],
                    file_name=artifact["name"],
                    mime=artifact["media_type"],
                    key=f"download-{artifact['artifact_id']}{key_suffix}",
                )


def _render_notifications(result: dict[str, Any]) -> None:
    include_all = is_admin() and st.checkbox("Show notifications from all users", key="automation_notifications_all")
    page = st.number_input("Notifications page", min_value=1, value=1, step=1, key="automation_notifications_page")
    if include_all or page > 1:
        try:
            result = api_get(
                "automation/notifications", params={"include_all": include_all, "offset": (page - 1) * 200}
            )
        except httpx.HTTPError as exc:
            st.error(helpers.format_error(exc, context="Could not load notifications"))
            return
    if st.button("Refresh notifications"):
        st.rerun()
    items = result.get("items", [])
    if not items:
        st.info("No notifications.")
        return
    for item in items:
        with st.container(border=True):
            st.write(f"Job {item['event_type'].lower()} · {item['created']}")
            if st.button("View job", key=f"view-notification-{item['notification_id']}"):
                state.automation_notification_job = item["job_id"]
            if item.get("read_at") is None and st.button(
                "Mark read", key=f"read-notification-{item['notification_id']}"
            ):
                api_post(f"automation/notifications/{item['notification_id']}/read")
                st.rerun()
    if state.get("automation_notification_job"):
        _render_job_detail(state.automation_notification_job, key_suffix="-notification")


def _render_schedules() -> None:  # noqa: PLR0915
    include_all = st.checkbox("Show schedules from all users", value=False) if is_admin() else False
    page = st.number_input("Schedules page", min_value=1, value=1, step=1, key="automation_schedules_page")
    try:
        definitions = _load_definitions()
        existing = api_get("automation/schedules", params={"include_all": include_all, "offset": (page - 1) * 200})
    except httpx.HTTPError as exc:
        st.error(helpers.format_error(exc, context="Could not load schedules"), icon="🚨")
        return
    target_options, target_labels = _job_targets(definitions)
    if not target_options:
        st.info("Create an enabled agent, task, or pipeline to schedule.")
        return
    labels = {item["schedule_id"]: item["name"] for item in existing}
    selected = st.selectbox("Schedule", [None, *labels], format_func=lambda key: labels[key] if key else "New schedule")
    current = next((item for item in existing if item["schedule_id"] == selected), {})
    name = st.text_input("Schedule name", value=current.get("name", ""))
    target_default = current.get("target_definition_id")
    target = st.selectbox(
        "Scheduled target",
        target_options,
        index=target_options.index(target_default) if target_default in target_options else 0,
        format_func=lambda key: target_labels[key],
    )
    selected_definition = next(item for item in definitions if item["definition_id"] == target)
    cron = st.text_input("Cron expression", value=current.get("cron_expression", "0 9 * * *"))
    timezone = st.text_input("IANA timezone", value=current.get("timezone", "UTC"))
    raw_input = st.text_area("Scheduled input (JSON)", value=_json_text(current.get("input", {})), height=150)
    policies = ("skip", "run_once", "catch_up")
    policy = st.selectbox("Missed runs", policies, index=policies.index(current.get("misfire_policy", "skip")))
    catch_up_limit = st.number_input(
        "Maximum catch-up runs", min_value=1, max_value=100, value=int(current.get("catch_up_limit", 1))
    )
    states = st.multiselect(
        "Notify when the job", ("SUCCEEDED", "FAILED", "CANCELLED"), default=current.get("notify_states", [])
    )
    enabled = st.checkbox("Schedule enabled", value=current.get("enabled", True))
    if current.get("next_run_at"):
        try:
            next_run = datetime.fromisoformat(current["next_run_at"].replace("Z", "+00:00")).astimezone(
                ZoneInfo(current["timezone"])
            )
            st.caption(f"Next run: {next_run.isoformat()} ({current['timezone']})")
        except (ValueError, KeyError):
            st.caption(f"Next run: {current['next_run_at']}")
    if current.get("last_error"):
        st.warning(current["last_error"])
    preview, save, delete = st.columns(3)
    if preview.button("Preview runs"):
        try:
            st.json(api_post("automation/schedules/preview", json={"cron_expression": cron, "timezone": timezone}))
        except httpx.HTTPError as exc:
            st.error(helpers.format_error(exc, context="Could not preview schedule"))
    if save.button("Save schedule", type="primary"):
        try:
            revision = (
                current.get("target_revision") if target == target_default else selected_definition["current_revision"]
            )
            body = {
                "name": name,
                "target_definition_id": target,
                "target_revision": revision,
                "cron_expression": cron,
                "timezone": timezone,
                "input": _parse_json_object(raw_input, "Scheduled input"),
                "enabled": enabled,
                "misfire_policy": policy,
                "catch_up_limit": catch_up_limit,
                "notify_states": states,
            }
            if selected:
                api_put(f"automation/schedules/{selected}", json=body)
            else:
                api_post("automation/schedules", json=body)
        except (ValueError, httpx.HTTPError) as exc:
            st.error(str(exc))
        else:
            st.rerun()
    if selected and delete.button("Delete schedule"):
        try:
            api_delete(f"automation/schedules/{selected}")
        except httpx.HTTPError as exc:
            st.error(helpers.format_error(exc, context="Could not delete schedule"))
        else:
            st.rerun()


def main() -> None:
    st.title("Agents")
    st.caption("Create versioned automation definitions, submit durable work, and inspect execution history.")
    try:
        notification_list = api_get("automation/notifications")
    except httpx.HTTPError:
        notification_list = {"items": [], "unread_count": 0}
    count = notification_list.get("unread_count", 0)
    notification_label = f"Notifications ({count})" if count else "Notifications"
    definitions_tab, submit_tab, jobs_tab, schedules_tab, notifications_tab = st.tabs(
        ["Definitions", "Submit Job", "Job History", "Schedules", notification_label]
    )
    with definitions_tab:
        _render_definitions()
    with submit_tab:
        _render_job_submit()
    with jobs_tab:
        _render_job_history()
    with schedules_tab:
        _render_schedules()
    with notifications_tab:
        _render_notifications(notification_list)


if __name__ == "__main__":
    main()
