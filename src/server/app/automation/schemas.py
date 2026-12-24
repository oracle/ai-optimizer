"""Strict schemas for versioned automation definitions."""

import hashlib
import json
import re
from datetime import datetime
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from jsonschema import Draft202012Validator, SchemaError
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

DefinitionKind = Literal["agent", "task", "pipeline", "skill", "guardrail", "evaluation", "execution_profile"]
GuardrailPlacement = Literal["input", "output"]
MemoryAccess = Literal["read", "append", "read_write"]

_DEFINITION_ID_PATTERN = re.compile(r"^aio_[a-z][a-z0-9_]*_[0-9a-f]{32}$")
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_PLACEHOLDER = re.compile(r"{{\s*([A-Za-z_][A-Za-z0-9_]*)\s*}}")


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class DefinitionMetadata(StrictModel):
    provenance: Literal["factory"] | None = None
    source: str | None = Field(default=None, max_length=255)


class DefinitionSpecBase(StrictModel):
    metadata: DefinitionMetadata = Field(default_factory=DefinitionMetadata)


class DefinitionReference(StrictModel):
    definition_id: str = Field(min_length=1, max_length=64)
    revision: int = Field(gt=0)

    @field_validator("definition_id")
    @classmethod
    def valid_definition_id(cls, value: str) -> str:
        if not _DEFINITION_ID_PATTERN.fullmatch(value):
            raise ValueError("definition_id is not a generated automation identifier")
        return value


class ModelBinding(StrictModel):
    provider: str = Field(min_length=1, max_length=128)
    id: str = Field(min_length=1, max_length=512)
    parameters: dict[str, Any] = Field(default_factory=dict)


class ToolBinding(StrictModel):
    name: str = Field(min_length=1, max_length=255)
    schema_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    retry_safety: Literal["unknown", "idempotent"] = "unknown"
    required_role: Literal["member", "admin"] = "member"


class VectorStoreBinding(StrictModel):
    database_alias: str = Field(min_length=1, max_length=255)
    vector_store: str = Field(min_length=1, max_length=128)


class AgentMemoryBinding(StrictModel):
    memory_store_id: str = Field(min_length=1, max_length=16)
    access: MemoryAccess = "read"


class RetryPolicy(StrictModel):
    max_retries: int = Field(default=0, ge=0, le=10)
    initial_backoff_seconds: float = Field(default=1, ge=0, le=3600)
    max_backoff_seconds: float = Field(default=60, ge=0, le=86400)
    retryable_categories: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_backoff(self) -> Self:
        if self.max_backoff_seconds < self.initial_backoff_seconds:
            raise ValueError("max_backoff_seconds must be at least initial_backoff_seconds")
        return self


class AgentDefinition(DefinitionSpecBase):
    kind: Literal["agent"]
    schema_version: Literal[1] = 1
    role: str = Field(min_length=1, max_length=1000)
    instructions: str = Field(min_length=1, max_length=65_536)
    default_model: ModelBinding | None = None


class SkillDefinition(DefinitionSpecBase):
    kind: Literal["skill"]
    schema_version: Literal[1] = 1
    content: str = Field(min_length=1, max_length=65_536)
    references: tuple[str, ...] = ()


class JsonSchemaGuardrailConfig(StrictModel):
    json_schema: dict[str, Any] = Field(alias="schema", serialization_alias="schema")

    @field_validator("json_schema")
    @classmethod
    def valid_schema(cls, value: dict[str, Any]) -> dict[str, Any]:
        _validate_json_schema(value, "configuration.schema")
        return value


class RegexGuardrailConfig(StrictModel):
    pattern: str = Field(min_length=1, max_length=8000)
    flags: tuple[Literal["IGNORECASE", "MULTILINE", "DOTALL"], ...] = ()

    @field_validator("pattern")
    @classmethod
    def valid_pattern(cls, value: str) -> str:
        try:
            re.compile(value)
        except re.error as exc:
            raise ValueError(f"invalid regular expression: {exc}") from None
        return value


class NumericGuardrailConfig(StrictModel):
    field: str = Field(min_length=1, max_length=255)
    minimum: float | None = None
    maximum: float | None = None

    @model_validator(mode="after")
    def valid_range(self) -> Self:
        if self.minimum is None and self.maximum is None:
            raise ValueError("numeric guardrail requires minimum or maximum")
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError("numeric guardrail minimum cannot exceed maximum")
        return self


class RequiredFieldsGuardrailConfig(StrictModel):
    fields: tuple[str, ...] = Field(min_length=1)


class LlmJudgeGuardrailConfig(StrictModel):
    model: ModelBinding
    prompt_template: str = Field(min_length=1, max_length=65_536)
    score_threshold: float = Field(ge=0, le=1)
    fail_open: bool = False


class PythonGuardrailConfig(StrictModel):
    code: str = Field(min_length=1, max_length=65_536)


GuardrailConfiguration = (
    JsonSchemaGuardrailConfig
    | RegexGuardrailConfig
    | NumericGuardrailConfig
    | RequiredFieldsGuardrailConfig
    | LlmJudgeGuardrailConfig
    | PythonGuardrailConfig
)


class GuardrailDefinition(DefinitionSpecBase):
    kind: Literal["guardrail"]
    schema_version: Literal[1] = 1
    mode: Literal["json_schema", "regex", "numeric", "required_fields", "llm_judge", "python"]
    configuration: GuardrailConfiguration
    execution_profile: DefinitionReference | None = None

    @model_validator(mode="after")
    def validate_python_profile(self) -> Self:
        expected_type = {
            "json_schema": JsonSchemaGuardrailConfig,
            "regex": RegexGuardrailConfig,
            "numeric": NumericGuardrailConfig,
            "required_fields": RequiredFieldsGuardrailConfig,
            "llm_judge": LlmJudgeGuardrailConfig,
            "python": PythonGuardrailConfig,
        }[self.mode]
        if not isinstance(self.configuration, expected_type):
            raise ValueError(f"configuration does not match {self.mode} guardrail mode")
        if self.mode == "python" and self.execution_profile is None:
            raise ValueError("python guardrails require an execution_profile")
        if self.mode != "python" and self.execution_profile is not None:
            raise ValueError("execution_profile is only valid for python guardrails")
        return self


class ExactMetric(StrictModel):
    type: Literal["exact"]
    expected_field: str = Field(min_length=1, max_length=255)
    actual_field: str = Field(min_length=1, max_length=255)


class RegexMetric(StrictModel):
    type: Literal["regex"]
    actual_field: str = Field(min_length=1, max_length=255)
    pattern: str = Field(min_length=1, max_length=8000)

    @field_validator("pattern")
    @classmethod
    def valid_pattern(cls, value: str) -> str:
        try:
            re.compile(value)
        except re.error as exc:
            raise ValueError(f"invalid regular expression: {exc}") from None
        return value


class JsonSchemaMetric(StrictModel):
    type: Literal["json_schema"]
    json_schema: dict[str, Any] = Field(alias="schema", serialization_alias="schema")

    @field_validator("json_schema")
    @classmethod
    def valid_schema(cls, value: dict[str, Any]) -> dict[str, Any]:
        _validate_json_schema(value, "metrics.schema")
        return value


class LlmCorrectnessMetric(StrictModel):
    type: Literal["llm_correctness"]
    model: ModelBinding
    prompt_template: str = Field(min_length=1, max_length=65_536)


EvaluationMetric = Annotated[
    ExactMetric | RegexMetric | JsonSchemaMetric | LlmCorrectnessMetric,
    Field(discriminator="type"),
]


class EvaluationDefinition(DefinitionSpecBase):
    kind: Literal["evaluation"]
    schema_version: Literal[1] = 1
    metrics: tuple[EvaluationMetric, ...] = Field(min_length=1)


class ExecutionLimits(StrictModel):
    cpu: float = Field(default=1, gt=0, le=64)
    memory_mb: int = Field(default=1024, ge=64, le=262_144)
    processes: int = Field(default=64, ge=1, le=4096)
    workspace_mb: int = Field(default=1024, ge=1, le=1_048_576)
    timeout_seconds: int = Field(default=900, ge=1, le=86_400)
    output_mb: int = Field(default=64, ge=1, le=4096)


class ExecutionProfileDefinition(DefinitionSpecBase):
    kind: Literal["execution_profile"]
    schema_version: Literal[1] = 1
    image: str = Field(min_length=1, max_length=1024)
    runner: Literal["local", "kubernetes"]
    network: Literal["disabled", "restricted"] = "disabled"
    limits: ExecutionLimits = Field(default_factory=ExecutionLimits)
    secret_references: tuple[str, ...] = ()

    @field_validator("image")
    @classmethod
    def immutable_image_digest(cls, value: str) -> str:
        repository, separator, digest = value.rpartition("@sha256:")
        if (
            not separator
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]*", repository)
            or not _SHA256_PATTERN.fullmatch(digest)
        ):
            raise ValueError("execution profile image must use an immutable sha256 digest")
        return value


class GuardrailAttachment(StrictModel):
    guardrail: DefinitionReference
    placement: GuardrailPlacement


class TaskDefinition(DefinitionSpecBase):
    kind: Literal["task"]
    schema_version: Literal[1] = 1
    agent: DefinitionReference | None = None
    input_schema: dict[str, Any]
    instruction_template: str = Field(min_length=1, max_length=65_536)
    expected_output: str = Field(min_length=1, max_length=8000)
    output_schema: dict[str, Any]
    model: ModelBinding | None = None
    tools: tuple[ToolBinding, ...] = ()
    skills: tuple[DefinitionReference, ...] = ()
    vector_stores: tuple[VectorStoreBinding, ...] = ()
    agent_memory: tuple[AgentMemoryBinding, ...] = ()
    guardrails: tuple[GuardrailAttachment, ...] = ()
    evaluations: tuple[DefinitionReference, ...] = ()
    execution_profile: DefinitionReference | None = None
    sandbox_command: tuple[str, ...] = ()
    sandbox_retry_safety: Literal["unknown", "idempotent"] = "unknown"
    sandbox_artifacts: tuple[str, ...] = Field(default=(), max_length=16)
    timeout_seconds: int = Field(default=900, ge=1, le=86_400)
    retry: RetryPolicy = Field(default_factory=RetryPolicy)

    @model_validator(mode="after")
    def validate_contract(self) -> Self:
        _validate_json_schema(self.input_schema, "input_schema")
        _validate_json_schema(self.output_schema, "output_schema")
        _validate_template(self.instruction_template, self.input_schema)
        if self.agent is None and self.model is not None:
            raise ValueError("model requires an agent reference")
        if self.agent is not None and self.model is None:
            raise ValueError("agent tasks require a model")
        if self.execution_profile and any(tool.name == "sandbox_execute" for tool in self.tools):
            raise ValueError("sandbox_execute is reserved for the selected execution profile")
        if self.sandbox_command:
            if self.execution_profile is None:
                raise ValueError("sandbox commands require an execution profile")
            if self.agent or self.model or self.tools or self.skills or self.vector_stores or self.agent_memory:
                raise ValueError("sandbox commands cannot use LLM task capabilities")
            if any(not part or "\x00" in part for part in self.sandbox_command):
                raise ValueError("sandbox commands must contain nonempty arguments")
        if self.sandbox_artifacts:
            if not self.sandbox_command:
                raise ValueError("sandbox artifacts require a sandbox command")
            for path in self.sandbox_artifacts:
                if len(path) > 255 or any(part in ("", ".", "..") for part in path.split("/")) or "\x00" in path:
                    raise ValueError("sandbox artifact paths must be relative and cannot contain traversal")
            _require_unique(self.sandbox_artifacts, lambda item: item, "sandbox_artifacts")
        _require_unique(self.tools, lambda item: item.name, "tools")
        _require_unique(self.skills, lambda item: (item.definition_id, item.revision), "skills")
        _require_unique(
            self.vector_stores,
            lambda item: (item.database_alias.casefold(), item.vector_store.casefold()),
            "vector_stores",
        )
        _require_unique(self.agent_memory, lambda item: item.memory_store_id, "agent_memory")
        _require_unique(
            self.guardrails,
            lambda item: (
                item.guardrail.definition_id,
                item.guardrail.revision,
                item.placement,
            ),
            "guardrails",
        )
        _require_unique(self.evaluations, lambda item: (item.definition_id, item.revision), "evaluations")
        return self


class PipelineNode(StrictModel):
    name: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
    task: DefinitionReference


class PipelineEdge(StrictModel):
    source: str
    source_output: str
    target: str
    target_input: str


class PipelineDefinition(DefinitionSpecBase):
    kind: Literal["pipeline"]
    schema_version: Literal[1] = 1
    input_schema: dict[str, Any]
    nodes: tuple[PipelineNode, ...] = Field(min_length=1)
    edges: tuple[PipelineEdge, ...] = ()
    outputs: dict[str, str] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_topology(self) -> Self:
        _validate_json_schema(self.input_schema, "input_schema")
        names = [node.name for node in self.nodes]
        if len(names) != len(set(names)):
            raise ValueError("pipeline node names must be unique")
        known = set(names)
        incoming = {name: 0 for name in names}
        adjacency = {name: [] for name in names}
        mapped_inputs: set[tuple[str, str]] = set()
        for edge in self.edges:
            if (edge.source not in known and edge.source != "$input") or edge.target not in known:
                raise ValueError("pipeline edges must reference existing nodes")
            if edge.source == edge.target:
                raise ValueError("pipeline nodes cannot depend on themselves")
            target_input = (edge.target, edge.target_input)
            if target_input in mapped_inputs:
                raise ValueError("pipeline node inputs can have only one mapping")
            mapped_inputs.add(target_input)
            if edge.source != "$input":
                adjacency[edge.source].append(edge.target)
                incoming[edge.target] += 1
        ready = [name for name, count in incoming.items() if count == 0]
        visited = 0
        while ready:
            current = ready.pop()
            visited += 1
            for target in adjacency[current]:
                incoming[target] -= 1
                if incoming[target] == 0:
                    ready.append(target)
        if visited != len(names):
            raise ValueError("pipeline must be acyclic")
        for value in self.outputs.values():
            node, separator, output = value.partition(".")
            if not separator or node not in known or not output:
                raise ValueError("pipeline outputs must use node.output mappings")
        return self


DefinitionSpec = Annotated[
    AgentDefinition
    | TaskDefinition
    | PipelineDefinition
    | SkillDefinition
    | GuardrailDefinition
    | EvaluationDefinition
    | ExecutionProfileDefinition,
    Field(discriminator="kind"),
]
DEFINITION_SPEC_ADAPTER = TypeAdapter(DefinitionSpec)


class DefinitionCreate(StrictModel):
    name: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=2000)
    spec: DefinitionSpec
    enabled: bool = True

    @field_validator("name", "description")
    @classmethod
    def strip_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("value must not be blank")
        return stripped


class DefinitionUpdate(StrictModel):
    observed_revision: int = Field(gt=0)
    name: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=2000)
    spec: DefinitionSpec
    enabled: bool = True

    @field_validator("name", "description")
    @classmethod
    def strip_text(cls, value: str | None) -> str | None:
        return DefinitionCreate.strip_text(value)


class DefinitionClone(StrictModel):
    name: str = Field(min_length=1, max_length=255)

    @field_validator("name")
    @classmethod
    def strip_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("value must not be blank")
        return value


class DefinitionSummary(StrictModel):
    definition_id: str
    kind: DefinitionKind
    name: str
    description: str | None
    current_revision: int
    enabled: bool
    archived: bool
    created_by: UUID | None
    updated_by: UUID | None
    created: datetime
    updated: datetime


class DefinitionRevision(StrictModel):
    definition_id: str
    revision: int
    schema_version: int
    spec: DefinitionSpec
    content_hash: str
    created: datetime


class DefinitionDetail(DefinitionSummary):
    revision: DefinitionRevision


class DefinitionDependency(StrictModel):
    owner_definition_id: str
    owner_revision: int
    dependency_definition_id: str
    dependency_revision: int
    relation: str


class ValidationIssue(StrictModel):
    field: str
    severity: Literal["error", "warning"] = "error"
    message: str


class ValidationResult(StrictModel):
    valid: bool
    issues: tuple[ValidationIssue, ...] = ()


class DefinitionValidationRequest(StrictModel):
    spec: dict[str, Any]


class CatalogEntry(StrictModel):
    key: str
    name: str
    available: bool
    reason: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class AutomationCatalog(StrictModel):
    models: tuple[CatalogEntry, ...]
    tools: tuple[CatalogEntry, ...]
    vector_stores: tuple[CatalogEntry, ...]
    memory_stores: tuple[CatalogEntry, ...]
    execution_profiles: tuple[CatalogEntry, ...]


def parse_definition_spec(value: dict[str, Any] | DefinitionSpec) -> DefinitionSpec:
    """Validate an arbitrary JSON-compatible definition specification."""
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    return DEFINITION_SPEC_ADAPTER.validate_python(value)


def canonical_spec_hash(spec: DefinitionSpec) -> str:
    """Hash one validated specification using canonical JSON."""
    payload = TypeAdapter(type(spec)).dump_python(spec, mode="json", exclude_none=True, by_alias=True)
    canonical = json.dumps(payload, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(canonical.encode()).hexdigest()


def definition_dependencies(spec: DefinitionSpec) -> tuple[tuple[DefinitionReference, DefinitionKind, str], ...]:
    """Return exact-revision references with their required kind and relation."""
    dependencies: list[tuple[DefinitionReference, DefinitionKind, str]] = []
    if isinstance(spec, TaskDefinition):
        if spec.agent is not None:
            dependencies.append((spec.agent, "agent", "agent"))
        dependencies.extend((skill, "skill", "skill") for skill in spec.skills)
        dependencies.extend((item.guardrail, "guardrail", f"guardrail_{item.placement}") for item in spec.guardrails)
        dependencies.extend((evaluation, "evaluation", "evaluation") for evaluation in spec.evaluations)
        if spec.execution_profile is not None:
            dependencies.append((spec.execution_profile, "execution_profile", "execution_profile"))
    elif isinstance(spec, PipelineDefinition):
        dependencies.extend(
            (node.task, "task", f"node:{hashlib.sha256(node.name.encode()).hexdigest()[:16]}") for node in spec.nodes
        )
    elif isinstance(spec, GuardrailDefinition) and spec.execution_profile is not None:
        dependencies.append((spec.execution_profile, "execution_profile", "execution_profile"))
    return tuple(dependencies)


def generate_definition_id(kind: DefinitionKind, value: UUID) -> str:
    """Generate a stable identifier independent of the mutable display name."""
    result = f"aio_{kind}_{value.hex}"
    if not _DEFINITION_ID_PATTERN.fullmatch(result):
        raise ValueError("invalid generated definition identifier")
    return result


def _validate_json_schema(schema: dict[str, Any], field: str) -> None:
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise ValueError(f"{field} is not a valid JSON Schema: {exc.message}") from None
    if schema.get("type") != "object" or not isinstance(schema.get("properties"), dict):
        raise ValueError(f"{field} must describe an object with properties")


def _validate_template(template: str, schema: dict[str, Any]) -> None:
    if "{%" in template or "{#" in template:
        raise ValueError("instruction_template supports placeholders only")
    placeholders = set(_PLACEHOLDER.findall(template))
    remainder = _PLACEHOLDER.sub("", template)
    if "{{" in remainder or "}}" in remainder:
        raise ValueError("instruction_template contains an invalid placeholder")
    properties = schema.get("properties", {})
    missing = sorted(placeholders - set(properties))
    if missing:
        raise ValueError(f"instruction_template placeholders are missing from input_schema: {', '.join(missing)}")
    required = set(schema.get("required", []))
    unsafe_optional = sorted(
        name for name in placeholders if name not in required and "default" not in properties[name]
    )
    if unsafe_optional:
        raise ValueError(
            "instruction_template placeholders must be required or have defaults: " + ", ".join(unsafe_optional)
        )


def _require_unique(values: tuple, key, field: str) -> None:
    identities = [key(value) for value in values]
    if len(identities) != len(set(identities)):
        raise ValueError(f"{field} must not contain duplicates")
