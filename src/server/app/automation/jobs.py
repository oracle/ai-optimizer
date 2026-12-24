"""Transactional repository for durable automation jobs and history."""

from __future__ import annotations

import json
from typing import Any, cast
from uuid import UUID, uuid4

import oracledb
from jsonschema import Draft202012Validator

from server.app.automation.telemetry import operation
from server.app.core.settings import settings
from server.app.database.config import require_core_pool
from server.app.database.sql import execute_sql
from server.app.models.litellm_utils import find_model

from .job_schemas import (
    JobArtifact,
    JobArtifactContent,
    JobAttempt,
    JobDetail,
    JobEvaluation,
    JobEvent,
    JobList,
    JobStep,
    JobSubmit,
    JobSummary,
    QueueEnvelope,
    WorkerAvailability,
)
from .queue import enqueue_work
from .schemas import (
    AgentDefinition,
    DefinitionKind,
    DefinitionSpec,
    EvaluationDefinition,
    ExecutionProfileDefinition,
    GuardrailDefinition,
    LlmJudgeGuardrailConfig,
    ModelBinding,
    PipelineDefinition,
    SkillDefinition,
    TaskDefinition,
    parse_definition_spec,
)

_JSON_SIZE = {"input": oracledb.DB_TYPE_JSON, "snapshot": oracledb.DB_TYPE_JSON}
_TERMINAL_JOB_STATUSES = frozenset({"SUCCEEDED", "FAILED", "CANCELLED"})
_MAX_JOB_INPUT_BYTES = 1024 * 1024
_MAX_EXECUTION_SNAPSHOT_BYTES = 8 * 1024 * 1024


class JobNotFoundError(LookupError):
    """Raised when a job is absent or not visible to its caller."""


class JobSubmissionError(ValueError):
    """Raised when an exact definition revision cannot be executed."""


class JobConflictError(RuntimeError):
    """Raised when an operation is incompatible with current job state."""


def _uuid(value: Any) -> UUID:
    return UUID(bytes=bytes(value))


def _optional_uuid(value: Any) -> UUID | None:
    return _uuid(value) if value is not None else None


async def _definition_revision(
    conn: oracledb.AsyncConnection,
    definition_id: str,
    revision: int | None,
    *,
    require_enabled: bool = True,
) -> tuple[str, str, int, DefinitionSpec]:
    revision_clause = "d.current_revision" if revision is None else ":revision"
    rows = await execute_sql(
        conn,
        f"""
        SELECT d.name, d.kind, r.revision, r.spec, d.enabled, d.archived
          FROM aio_definitions d
          JOIN aio_definition_revisions r
            ON r.definition_id = d.definition_id
           AND r.revision = {revision_clause}
         WHERE d.definition_id = :definition_id
        """,
        binds={"definition_id": definition_id, **({"revision": revision} if revision is not None else {})},
        max_rows=1,
    )
    if not rows:
        raise JobSubmissionError(f"Definition revision {definition_id}@{revision or 'current'} was not found")
    name, kind, resolved_revision, raw_spec, enabled, archived = rows[0]
    if require_enabled and (not enabled or archived):
        raise JobSubmissionError("The selected definition is disabled or archived")
    return str(name), str(kind).lower(), int(resolved_revision), parse_definition_spec(raw_spec)


def _validate_instance(instance: dict[str, Any], schema: dict[str, Any], field: str) -> None:
    errors = sorted(Draft202012Validator(schema).iter_errors(instance), key=lambda error: list(error.path))
    if not errors:
        return
    error = errors[0]
    path = ".".join(str(part) for part in error.path)
    location = f"{field}.{path}" if path else field
    raise JobSubmissionError(f"{location}: {error.message}")


def _resolved_model(binding: ModelBinding) -> dict[str, Any]:
    configured = find_model(binding.provider, binding.id, model_type="ll", enabled_only=True, case_insensitive=True)
    if configured is None or configured.status != "available":
        raise JobSubmissionError(f"Model {binding.provider}/{binding.id} is not enabled and available")
    parameters = {
        name: binding.parameters.get(name, getattr(configured, name))
        for name in ("temperature", "top_p", "max_tokens", "frequency_penalty", "presence_penalty")
        if binding.parameters.get(name, getattr(configured, name)) is not None
    }
    return {"provider": binding.provider, "id": binding.id, "parameters": parameters}


async def _snapshot_profile(conn: oracledb.AsyncConnection, ref) -> dict[str, Any]:
    from .runners.base import RunnerError  # noqa: PLC0415
    from .runners.config import configured_runner  # noqa: PLC0415

    name, kind, revision, profile = await _definition_revision(conn, ref.definition_id, ref.revision)
    if kind != "execution_profile" or not isinstance(profile, ExecutionProfileDefinition):
        raise JobSubmissionError("Sandbox execution profile is invalid")
    try:
        configured_runner(profile)
    except RunnerError as exc:
        raise JobSubmissionError(str(exc)) from exc
    return {
        "definition_id": ref.definition_id,
        "revision": revision,
        "name": name,
        "spec": profile.model_dump(mode="json"),
    }


async def _snapshot_task(  # noqa: PLR0912, PLR0915
    conn: oracledb.AsyncConnection,
    definition_id: str,
    revision: int,
    user_id: UUID,
    *,
    use_agent_memory: bool = True,
) -> dict[str, Any]:
    name, kind, resolved_revision, spec = await _definition_revision(conn, definition_id, revision)
    if kind != "task" or not isinstance(spec, TaskDefinition):
        raise JobSubmissionError(f"{definition_id}@{revision} is not a task")
    if not spec.sandbox_command and (spec.agent is None or spec.model is None):
        raise JobSubmissionError("The task needs an agent and model or a sandbox command")
    agent_snapshot = None
    if spec.agent is not None:
        agent_name, agent_kind, agent_revision, agent_spec = await _definition_revision(
            conn, spec.agent.definition_id, spec.agent.revision
        )
        if agent_kind != "agent" or not isinstance(agent_spec, AgentDefinition):
            raise JobSubmissionError("The task's exact agent revision is invalid")
        agent_snapshot = {
            "definition_id": spec.agent.definition_id,
            "revision": agent_revision,
            "name": agent_name,
            "spec": agent_spec.model_dump(mode="json", exclude_none=True, by_alias=True),
        }
    profile_snapshot = await _snapshot_profile(conn, spec.execution_profile) if spec.execution_profile else None
    from .validation import _validate_memory_stores, _validate_vector_stores  # noqa: PLC0415

    store_issues = _validate_vector_stores(spec) + (_validate_memory_stores(spec) if use_agent_memory else [])
    if store_issues:
        raise JobSubmissionError("; ".join(f"{issue.field}: {issue.message}" for issue in store_issues))
    if spec.tools:
        from .tools import selected_tools  # noqa: PLC0415

        try:
            await selected_tools(spec, user_id)
        except ValueError as exc:
            raise JobSubmissionError(str(exc)) from exc
    skills = []
    for reference in spec.skills:
        skill_name, skill_kind, skill_revision, skill = await _definition_revision(
            conn, reference.definition_id, reference.revision
        )
        if skill_kind != "skill" or not isinstance(skill, SkillDefinition):
            raise JobSubmissionError("The task references an invalid skill revision")
        if skill.references:
            raise JobSubmissionError("Skill references require a supported reference resolver")
        skills.append(
            {
                "definition_id": reference.definition_id,
                "revision": skill_revision,
                "name": skill_name,
                "content": skill.content,
            }
        )
    model = (
        find_model(spec.model.provider, spec.model.id, model_type="ll", enabled_only=True, case_insensitive=True)
        if spec.model is not None
        else None
    )
    if skills and (model is None or not model.max_input_tokens):
        raise JobSubmissionError("The selected model needs an input token limit to use skills")
    if skills and model is not None and model.max_input_tokens is not None:
        skill_bytes = sum(len(item["content"].encode("utf-8")) for item in skills)
        if skill_bytes > model.max_input_tokens:
            raise JobSubmissionError("The selected skills exceed the model input token limit")
    guardrails = []
    for attachment in spec.guardrails:
        reference = attachment.guardrail
        name, kind, guardrail_revision, guardrail = await _definition_revision(
            conn, reference.definition_id, reference.revision
        )
        if kind != "guardrail" or not isinstance(guardrail, GuardrailDefinition):
            raise JobSubmissionError("The task references an invalid guardrail revision")
        item = {
            "definition_id": reference.definition_id,
            "revision": guardrail_revision,
            "name": name,
            "placement": attachment.placement,
            "spec": guardrail.model_dump(mode="json", by_alias=True),
        }
        if guardrail.mode == "llm_judge":
            if not isinstance(guardrail.configuration, LlmJudgeGuardrailConfig):
                raise JobSubmissionError("The judge guardrail configuration is invalid")
            item["resolved_model"] = _resolved_model(guardrail.configuration.model)
        elif guardrail.mode == "python":
            assert guardrail.execution_profile is not None
            item["resolved_profile"] = await _snapshot_profile(conn, guardrail.execution_profile)
        guardrails.append(item)
    evaluations = []
    for reference in spec.evaluations:
        evaluation_name, kind, evaluation_revision, evaluation = await _definition_revision(
            conn, reference.definition_id, reference.revision
        )
        if kind != "evaluation" or not isinstance(evaluation, EvaluationDefinition):
            raise JobSubmissionError("The task references an invalid evaluation revision")
        metrics = []
        for metric in evaluation.metrics:
            item = metric.model_dump(mode="json", by_alias=True)
            if metric.type == "llm_correctness":
                item["resolved_model"] = _resolved_model(metric.model)
            metrics.append(item)
        evaluations.append(
            {
                "definition_id": reference.definition_id,
                "revision": evaluation_revision,
                "name": evaluation_name,
                "metrics": metrics,
            }
        )
    return {
        "definition_id": definition_id,
        "revision": resolved_revision,
        "name": name,
        "spec": spec.model_dump(mode="json", exclude_none=True, by_alias=True),
        "resolved_model": _resolved_model(spec.model) if spec.model is not None else None,
        "skills": skills,
        "guardrails": guardrails,
        "evaluations": evaluations,
        "agent": agent_snapshot,
        "resolved_profile": profile_snapshot,
    }


async def _build_snapshot(
    conn: oracledb.AsyncConnection,
    target_definition_id: str,
    target_revision: int | None,
    submitted_by: UUID,
    submitted_roles: frozenset[str],
    *,
    use_agent_memory: bool = True,
) -> tuple[dict[str, Any], DefinitionSpec, int, str]:
    name, kind, revision, spec = await _definition_revision(conn, target_definition_id, target_revision)
    if kind not in {"agent", "task", "pipeline"}:
        raise JobSubmissionError("Jobs can target only an agent, task, or pipeline")
    snapshot: dict[str, Any] = {
        "schema_version": 1,
        "submitted_by": {"user_id": str(submitted_by), "roles": sorted(submitted_roles)},
        "target": {
            "definition_id": target_definition_id,
            "revision": revision,
            "kind": kind,
            "name": name,
            "spec": spec.model_dump(mode="json", exclude_none=True, by_alias=True),
        },
        "tasks": {},
    }
    if isinstance(spec, AgentDefinition):
        if spec.default_model is None:
            raise JobSubmissionError("Direct agent execution requires a default model")
        snapshot["target"]["resolved_model"] = _resolved_model(spec.default_model)
    elif isinstance(spec, TaskDefinition):
        snapshot["tasks"]["task"] = await _snapshot_task(
            conn, target_definition_id, revision, submitted_by, use_agent_memory=use_agent_memory
        )
    elif isinstance(spec, PipelineDefinition):
        for node in spec.nodes:
            snapshot["tasks"][node.name] = await _snapshot_task(
                conn,
                node.task.definition_id,
                node.task.revision,
                submitted_by,
                use_agent_memory=use_agent_memory,
            )
    return snapshot, spec, revision, kind


def _pipeline_step_inputs(spec: PipelineDefinition, job_input: dict[str, Any]) -> dict[str, dict[str, Any]]:
    values: dict[str, dict[str, Any]] = {node.name: {} for node in spec.nodes}
    for edge in spec.edges:
        if edge.source == "$input" and edge.source_output in job_input:
            values[edge.target][edge.target_input] = job_input[edge.source_output]
    return values


def _initial_nodes(spec: PipelineDefinition) -> set[str]:
    dependent = {edge.target for edge in spec.edges if edge.source != "$input"}
    return {node.name for node in spec.nodes} - dependent


async def record_event(
    conn: oracledb.AsyncConnection,
    job_id: UUID,
    event_type: str,
    payload: dict[str, Any],
    *,
    step_id: UUID | None = None,
) -> None:
    await execute_sql(
        conn,
        """
        INSERT INTO aio_job_events (event_id, job_id, step_id, event_type, payload)
        VALUES (:event_id, :job_id, :step_id, :event_type, :payload)
        """,
        binds={
            "event_id": uuid4().bytes,
            "job_id": job_id.bytes,
            "step_id": step_id.bytes if step_id else None,
            "event_type": event_type,
            "payload": payload,
        },
        input_sizes={"payload": oracledb.DB_TYPE_JSON},
        ignored_error_codes=frozenset(),
    )


async def _resolve_submission(
    conn: oracledb.AsyncConnection,
    body: JobSubmit | None,
    user_id: UUID,
    roles: frozenset[str],
    rerun_of_job_id: UUID | None,
    use_current_revision: bool,
) -> tuple[JobSubmit, dict[str, Any], DefinitionSpec, int, str]:
    if rerun_of_job_id is not None:
        original = await _get_job_with_connection(conn, rerun_of_job_id, user_id, "admin" in roles)
        body = JobSubmit(
            target_definition_id=original.target_definition_id,
            input=original.input,
            use_agent_memory=original.execution_snapshot.get("use_agent_memory", True),
        )
        if not use_current_revision:
            snapshot = {
                **original.execution_snapshot,
                "submitted_by": {"user_id": str(user_id), "roles": sorted(roles)},
            }
            spec = parse_definition_spec(snapshot["target"]["spec"])
            return body, snapshot, spec, original.target_revision, original.target_kind
    if body is None:
        raise JobSubmissionError("Job input is required")
    snapshot, spec, revision, kind = await _build_snapshot(
        conn, body.target_definition_id, body.target_revision, user_id, roles, use_agent_memory=body.use_agent_memory
    )
    snapshot["use_agent_memory"] = body.use_agent_memory
    return body, snapshot, spec, revision, kind


async def enqueue_job_in_transaction(
    conn: oracledb.AsyncConnection,
    body: JobSubmit | None,
    user_id: UUID,
    roles: frozenset[str],
    *,
    job_id: UUID,
    rerun_of_job_id: UUID | None = None,
    use_current_revision: bool = False,
) -> None:
    """Freeze and enqueue a job in the caller's existing transaction."""
    body, snapshot, spec, revision, kind = await _resolve_submission(
        conn, body, user_id, roles, rerun_of_job_id, use_current_revision
    )
    if len(json.dumps(body.input, ensure_ascii=False).encode("utf-8")) > _MAX_JOB_INPUT_BYTES:
        raise JobSubmissionError("Job input exceeds the 1 MB limit")
    if len(json.dumps(snapshot, ensure_ascii=False).encode("utf-8")) > _MAX_EXECUTION_SNAPSHOT_BYTES:
        raise JobSubmissionError("The resolved execution snapshot exceeds the 8 MB limit")
    if isinstance(spec, AgentDefinition):
        if set(body.input) != {"prompt"} or not isinstance(body.input.get("prompt"), str):
            raise JobSubmissionError("Direct agent input must be an object containing only string field 'prompt'")
    elif isinstance(spec, (TaskDefinition, PipelineDefinition)):
        _validate_instance(body.input, spec.input_schema, "input")

    await execute_sql(
        conn,
        """
        INSERT INTO aio_jobs
            (job_id, submitted_by_user_id, target_definition_id, target_revision,
             target_kind, status, input, execution_snapshot, rerun_of_job_id, queued)
        VALUES
            (:job_id, :user_id, :definition_id, :revision,
             :kind, 'QUEUED', :input, :snapshot, :rerun_of_job_id, SYSTIMESTAMP)
        """,
        binds={
            "job_id": job_id.bytes,
            "user_id": user_id.bytes,
            "definition_id": body.target_definition_id,
            "revision": revision,
            "kind": kind,
            "input": body.input,
            "snapshot": snapshot,
            "rerun_of_job_id": rerun_of_job_id.bytes if rerun_of_job_id else None,
        },
        input_sizes=_JSON_SIZE,
        ignored_error_codes=frozenset(),
    )

    if body.notify_states:
        await execute_sql(
            conn,
            "INSERT INTO aio_job_notification_preferences (job_id, owner_user_id, notify_states) "
            "VALUES (:job_id, :owner, :states)",
            {"job_id": job_id.bytes, "owner": user_id.bytes, "states": list(body.notify_states)},
            input_sizes={"states": oracledb.DB_TYPE_JSON},
            ignored_error_codes=frozenset(),
        )

    if isinstance(spec, AgentDefinition):
        step_specs = [("agent", body.target_definition_id, revision, body.input, True)]
    elif isinstance(spec, TaskDefinition):
        step_specs = [("task", body.target_definition_id, revision, body.input, True)]
    elif isinstance(spec, PipelineDefinition):
        inputs = _pipeline_step_inputs(spec, body.input)
        ready = _initial_nodes(spec)
        step_specs = [
            (node.name, node.task.definition_id, node.task.revision, inputs[node.name], node.name in ready)
            for node in spec.nodes
        ]
    else:  # pragma: no cover - _build_snapshot rejects other kinds
        raise JobSubmissionError("Unsupported job target")

    for node_name, definition_id, step_revision, step_input, ready in step_specs:
        step_id = uuid4()
        if ready and isinstance(spec, PipelineDefinition):
            task_spec = TaskDefinition.model_validate(snapshot["tasks"][node_name]["spec"])
            _validate_instance(step_input, task_spec.input_schema, f"steps.{node_name}.input")
        await execute_sql(
            conn,
            """
            INSERT INTO aio_job_steps
                (step_id, job_id, node_name, definition_id, revision, status, input, queued)
            VALUES
                (:step_id, :job_id, :node_name, :definition_id, :revision,
                 :status, :input, CASE WHEN :ready = 1 THEN SYSTIMESTAMP END)
            """,
            binds={
                "step_id": step_id.bytes,
                "job_id": job_id.bytes,
                "node_name": node_name,
                "definition_id": definition_id,
                "revision": step_revision,
                "status": "QUEUED" if ready else "WAITING",
                "input": step_input,
                "ready": int(ready),
            },
            input_sizes={"input": oracledb.DB_TYPE_JSON},
            ignored_error_codes=frozenset(),
        )
        if ready:
            await enqueue_work(conn, QueueEnvelope(job_id=job_id, step_id=step_id))
            await record_event(conn, job_id, "STEP_QUEUED", {"node_name": node_name}, step_id=step_id)
    await record_event(
        conn,
        job_id,
        "JOB_SUBMITTED",
        {"target_definition_id": body.target_definition_id, "target_revision": revision},
    )


@operation("job.submit")
async def submit_job(
    body: JobSubmit | None,
    user_id: UUID,
    roles: frozenset[str],
    *,
    rerun_of_job_id: UUID | None = None,
    use_current_revision: bool = False,
    idempotency_key: str | None = None,
) -> JobDetail:
    """Freeze an exact execution graph and enqueue its runnable steps atomically."""
    pool = require_core_pool()
    job_id = uuid4()
    async with pool.acquire() as conn:
        previous_autocommit = conn.autocommit
        conn.autocommit = False
        try:
            if idempotency_key is not None:
                from .idempotency import reserve  # noqa: PLC0415

                request = {
                    "body": body.model_dump(mode="json") if body else None,
                    "rerun_of": str(rerun_of_job_id) if rerun_of_job_id else None,
                    "use_current_revision": use_current_revision,
                }
                if body is None:
                    raise JobSubmissionError("Idempotency requires an explicit job target")
                scoped_key = f"{body.target_definition_id}:{idempotency_key}"
                previous_id = await reserve(conn, user_id, "job", scoped_key, request, str(job_id))
                if previous_id != str(job_id):
                    await conn.rollback()
                    return await get_job(UUID(previous_id), user_id, is_admin="admin" in roles)
            await enqueue_job_in_transaction(
                conn,
                body,
                user_id,
                roles,
                job_id=job_id,
                rerun_of_job_id=rerun_of_job_id,
                use_current_revision=use_current_revision,
            )
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise
        finally:
            conn.autocommit = previous_autocommit
    return await get_job(job_id, user_id, is_admin="admin" in roles)


async def rerun_job(
    job_id: UUID, user_id: UUID, roles: frozenset[str], *, use_current_revision: bool = False
) -> JobDetail:
    """Submit a visible job's saved inputs against its snapshot or the current revision."""
    return await submit_job(None, user_id, roles, rerun_of_job_id=job_id, use_current_revision=use_current_revision)


def _summary(row: tuple) -> JobSummary:
    return JobSummary(
        job_id=_uuid(row[0]),
        submitted_by_user_id=_uuid(row[1]),
        target_definition_id=row[2],
        target_revision=int(row[3]),
        target_kind=cast(DefinitionKind, str(row[4]).lower()),
        status=row[5],
        cancel_requested=bool(row[6]),
        rerun_of_job_id=_optional_uuid(row[7]),
        created=row[8],
        queued=row[9],
        started=row[10],
        finished=row[11],
    )


_SUMMARY_COLUMNS = (
    "job_id, submitted_by_user_id, target_definition_id, target_revision, target_kind, status, "
    "cancel_requested, rerun_of_job_id, created, queued, started, finished"
)


async def worker_availability(conn: oracledb.AsyncConnection, stale_seconds: int = 30) -> WorkerAvailability:
    rows = await execute_sql(
        conn,
        """
        SELECT COUNT(*), COALESCE(SUM(concurrency), 0), COALESCE(SUM(active_tasks), 0)
          FROM aio_worker_heartbeats
         WHERE status = 'READY'
           AND updated >= SYSTIMESTAMP - NUMTODSINTERVAL(:stale_seconds, 'SECOND')
        """,
        binds={"stale_seconds": stale_seconds},
        max_rows=1,
    )
    if not rows:  # pragma: no cover - aggregate SELECT always returns one row
        raise RuntimeError("Worker availability query returned no row")
    ready, capacity, active = rows[0]
    exception_rows = await execute_sql(
        conn,
        """
        SELECT SUM(total) FROM (
            SELECT COUNT(*) AS total FROM "AQ$AIO_JOB_WORK_QUEUE"
             WHERE (queue = 'AIO_JOB_WORK_EXCEPTION_QUEUE' AND msg_state = 'READY')
                OR (queue = 'AIO_JOB_WORK_QUEUE' AND msg_state = 'RETRYEXPIRED')
            UNION ALL
            SELECT COUNT(*) AS total FROM "AQ$AIO_JOB_EVALUATION_QUEUE"
             WHERE (queue = 'AIO_JOB_EVAL_EXCEPTION_QUEUE' AND msg_state = 'READY')
                OR (queue = 'AIO_JOB_EVALUATION_QUEUE' AND msg_state = 'RETRYEXPIRED')
            UNION ALL
            SELECT COUNT(*) AS total FROM "AQ$AIO_SCHEDULE_TICK_QUEUE"
             WHERE (queue = 'AIO_SCHEDULE_TICK_EXCEPTION' AND msg_state = 'READY')
                OR (queue = 'AIO_SCHEDULE_TICK_QUEUE' AND msg_state = 'RETRYEXPIRED')
        )
        """,
        max_rows=1,
    )
    if not exception_rows:  # pragma: no cover - aggregate SELECT always returns one row
        raise RuntimeError("TXEventQ exception query returned no row")
    return WorkerAvailability(
        available=int(ready) > 0,
        ready_workers=int(ready),
        capacity=int(capacity),
        active_tasks=int(active),
        exception_messages=int(exception_rows[0][0]),
    )


async def list_jobs(
    user_id: UUID,
    *,
    is_admin: bool,
    limit: int = 100,
    offset: int = 0,
) -> JobList:
    pool = require_core_pool()
    async with pool.acquire() as conn:
        where = "" if is_admin else "WHERE submitted_by_user_id = :user_id"
        rows = await execute_sql(
            conn,
            f"SELECT {_SUMMARY_COLUMNS} FROM aio_jobs {where} ORDER BY created DESC "
            "OFFSET :offset ROWS FETCH NEXT :limit ROWS ONLY",
            binds={
                **({} if is_admin else {"user_id": user_id.bytes}),
                "offset": offset,
                "limit": limit,
            },
            max_rows=limit,
        )
        workers = await worker_availability(conn)
    return JobList(jobs=tuple(_summary(row) for row in rows or []), workers=workers)


def _step(row: tuple) -> JobStep:
    return JobStep(
        step_id=_uuid(row[0]),
        node_name=row[1],
        definition_id=row[2],
        revision=int(row[3]),
        status=row[4],
        input=row[5],
        output=row[6],
        error=row[7],
        attempt_count=int(row[8]),
        created=row[9],
        queued=row[10],
        started=row[11],
        finished=row[12],
    )


def _attempt(row: tuple) -> JobAttempt:
    return JobAttempt(
        attempt_id=_uuid(row[0]),
        step_id=_uuid(row[1]),
        attempt_number=int(row[2]),
        worker_id=row[3],
        queue_message_id=bytes(row[4]).hex() if row[4] is not None else None,
        status=row[5],
        usage=row[6],
        error=row[7],
        started=row[8],
        finished=row[9],
    )


async def _get_job_with_connection(
    conn: oracledb.AsyncConnection,
    job_id: UUID,
    user_id: UUID,
    is_admin: bool,
    *,
    detail_limit: int = 200,
    steps_offset: int = 0,
    attempts_offset: int = 0,
    evaluations_offset: int = 0,
) -> JobDetail:
    owner_clause = "" if is_admin else "AND submitted_by_user_id = :user_id"
    rows = await execute_sql(
        conn,
        f"SELECT {_SUMMARY_COLUMNS}, JSON_SERIALIZE(input RETURNING CLOB), output, error, "
        "JSON_SERIALIZE(execution_snapshot RETURNING CLOB) "
        f"FROM aio_jobs WHERE job_id = :job_id {owner_clause}",
        binds={"job_id": job_id.bytes, **({} if is_admin else {"user_id": user_id.bytes})},
        max_rows=1,
    )
    if not rows:
        raise JobNotFoundError("Job was not found")
    row = rows[0]
    summary = _summary(row[:12])
    step_rows = await execute_sql(
        conn,
        """
        SELECT step_id, node_name, definition_id, revision, status, input, output, error,
               attempt_count, created, queued, started, finished
          FROM aio_job_steps
         WHERE job_id = :job_id
         ORDER BY created, node_name OFFSET :offset ROWS FETCH NEXT :limit ROWS ONLY
        """,
        binds={"job_id": job_id.bytes, "offset": steps_offset, "limit": detail_limit},
        max_rows=detail_limit,
    )
    attempt_rows = await execute_sql(
        conn,
        """
        SELECT a.attempt_id, a.step_id, a.attempt_number, a.worker_id, a.queue_message_id,
               a.status, a.usage, a.error, a.started, a.finished
          FROM aio_job_attempts a
          JOIN aio_job_steps s ON s.step_id = a.step_id
         WHERE s.job_id = :job_id
         ORDER BY a.started, a.attempt_number, a.attempt_id OFFSET :offset ROWS FETCH NEXT :limit ROWS ONLY
        """,
        binds={"job_id": job_id.bytes, "offset": attempts_offset, "limit": detail_limit},
        max_rows=detail_limit,
    )
    evaluation_rows = await execute_sql(
        conn,
        """
        SELECT evaluation_id, step_id, definition_id, revision, status, report, created, finished
          FROM aio_job_evaluations WHERE job_id = :job_id ORDER BY created, evaluation_id
          OFFSET :offset ROWS FETCH NEXT :limit ROWS ONLY
        """,
        binds={"job_id": job_id.bytes, "offset": evaluations_offset, "limit": detail_limit},
        max_rows=detail_limit,
        ignored_error_codes=frozenset(),
    )
    return JobDetail(
        **summary.model_dump(),
        event_retention_days=settings.automation_event_retention_days,
        artifact_retention_days=settings.automation_artifact_retention_days,
        input=json.loads(row[12]),
        output=row[13],
        error=row[14],
        execution_snapshot=json.loads(row[15]),
        steps=tuple(_step(item) for item in step_rows or []),
        attempts=tuple(_attempt(item) for item in attempt_rows or []),
        evaluations=tuple(
            JobEvaluation(
                evaluation_id=_uuid(item[0]),
                step_id=_uuid(item[1]),
                definition_id=item[2],
                revision=int(item[3]),
                status=item[4],
                report=item[5],
                created=item[6],
                finished=item[7],
            )
            for item in evaluation_rows or []
        ),
    )


async def get_job(
    job_id: UUID,
    user_id: UUID,
    *,
    is_admin: bool,
    detail_limit: int = 200,
    steps_offset: int = 0,
    attempts_offset: int = 0,
    evaluations_offset: int = 0,
) -> JobDetail:
    pool = require_core_pool()
    async with pool.acquire() as conn:
        return await _get_job_with_connection(
            conn,
            job_id,
            user_id,
            is_admin,
            detail_limit=detail_limit,
            steps_offset=steps_offset,
            attempts_offset=attempts_offset,
            evaluations_offset=evaluations_offset,
        )


async def cancel_job(job_id: UUID, user_id: UUID, *, is_admin: bool) -> JobDetail:
    pool = require_core_pool()
    async with pool.acquire() as conn:
        previous_autocommit = conn.autocommit
        conn.autocommit = False
        try:
            owner_clause = "" if is_admin else "AND submitted_by_user_id = :user_id"
            rows = await execute_sql(
                conn,
                f"SELECT status FROM aio_jobs WHERE job_id = :job_id {owner_clause} FOR UPDATE",
                binds={"job_id": job_id.bytes, **({} if is_admin else {"user_id": user_id.bytes})},
            )
            if not rows:
                raise JobNotFoundError("Job was not found")
            job_status = rows[0][0]
            if job_status in _TERMINAL_JOB_STATUSES:
                raise JobConflictError(f"Job is already {job_status.lower()}")
            await execute_sql(
                conn,
                """
                UPDATE aio_jobs
                   SET cancel_requested = TRUE,
                       status = CASE WHEN EXISTS (
                           SELECT 1 FROM aio_job_steps s WHERE s.job_id = :job_id AND s.status = 'RUNNING'
                       ) THEN 'CANCEL_REQUESTED' ELSE 'CANCELLED' END,
                       finished = CASE WHEN NOT EXISTS (
                           SELECT 1 FROM aio_job_steps s WHERE s.job_id = :job_id AND s.status = 'RUNNING'
                       ) THEN SYSTIMESTAMP ELSE finished END
                 WHERE job_id = :job_id
                """,
                binds={"job_id": job_id.bytes},
                ignored_error_codes=frozenset(),
            )
            await execute_sql(
                conn,
                """
                UPDATE aio_job_steps
                   SET status = 'CANCELLED', finished = SYSTIMESTAMP
                 WHERE job_id = :job_id AND status IN ('WAITING', 'QUEUED')
                """,
                binds={"job_id": job_id.bytes},
                ignored_error_codes=frozenset(),
            )
            await record_event(conn, job_id, "JOB_CANCEL_REQUESTED", {})
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise
        finally:
            conn.autocommit = previous_autocommit
    return await get_job(job_id, user_id, is_admin=is_admin)


async def list_events(
    job_id: UUID,
    user_id: UUID,
    *,
    is_admin: bool,
    after: int = 0,
    limit: int = 200,
) -> tuple[JobEvent, ...]:
    pool = require_core_pool()
    async with pool.acquire() as conn:
        await _get_job_with_connection(conn, job_id, user_id, is_admin)
        rows = await execute_sql(
            conn,
            """
            SELECT event_sequence, event_id, job_id, step_id, event_type, payload, created
              FROM aio_job_events
             WHERE job_id = :job_id AND event_sequence > :after
             ORDER BY event_sequence
             FETCH FIRST :limit ROWS ONLY
            """,
            binds={"job_id": job_id.bytes, "after": after, "limit": limit},
            max_rows=limit,
        )
    return tuple(
        JobEvent(
            event_sequence=int(row[0]),
            event_id=_uuid(row[1]),
            job_id=_uuid(row[2]),
            step_id=_optional_uuid(row[3]),
            event_type=row[4],
            payload=row[5],
            created=row[6],
        )
        for row in rows or []
    )


async def list_artifacts(
    job_id: UUID,
    user_id: UUID,
    *,
    is_admin: bool,
    limit: int = 200,
    offset: int = 0,
) -> tuple[JobArtifact, ...]:
    pool = require_core_pool()
    async with pool.acquire() as conn:
        await _get_job_with_connection(conn, job_id, user_id, is_admin)
        rows = await execute_sql(
            conn,
            """
            SELECT artifact_id, job_id, step_id, name, media_type, size_bytes, created, attempt_id, sha256
              FROM aio_job_artifacts WHERE job_id = :job_id ORDER BY created, artifact_id
              OFFSET :offset ROWS FETCH NEXT :limit ROWS ONLY
            """,
            binds={"job_id": job_id.bytes, "limit": limit, "offset": offset},
            max_rows=limit,
        )
    return tuple(
        JobArtifact(
            artifact_id=_uuid(row[0]),
            job_id=_uuid(row[1]),
            step_id=_optional_uuid(row[2]),
            name=row[3],
            media_type=row[4],
            size_bytes=int(row[5]),
            created=row[6],
            attempt_id=_optional_uuid(row[7]),
            sha256=row[8],
        )
        for row in rows or []
    )


async def get_artifact(
    artifact_id: UUID,
    user_id: UUID,
    *,
    is_admin: bool,
) -> JobArtifactContent:
    pool = require_core_pool()
    async with pool.acquire() as conn:
        owner_clause = "" if is_admin else "AND j.submitted_by_user_id = :user_id"
        rows = await execute_sql(
            conn,
            f"""
            SELECT a.artifact_id, a.job_id, a.step_id, a.name, a.media_type,
                   a.size_bytes, a.created, a.content, a.attempt_id, a.sha256
              FROM aio_job_artifacts a
              JOIN aio_jobs j ON j.job_id = a.job_id
             WHERE a.artifact_id = :artifact_id {owner_clause}
            """,
            binds={
                "artifact_id": artifact_id.bytes,
                **({} if is_admin else {"user_id": user_id.bytes}),
            },
            max_rows=1,
        )
    if not rows:
        raise JobNotFoundError("Artifact was not found")
    row = rows[0]
    return JobArtifactContent(
        artifact_id=_uuid(row[0]),
        job_id=_uuid(row[1]),
        step_id=_optional_uuid(row[2]),
        name=row[3],
        media_type=row[4],
        size_bytes=int(row[5]),
        created=row[6],
        content=row[7],
        attempt_id=_optional_uuid(row[8]),
        sha256=row[9],
    )
