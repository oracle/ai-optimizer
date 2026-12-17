"""Authenticated automation definition and catalog endpoints."""

import asyncio
import hashlib
import json
from datetime import UTC, datetime
from typing import Annotated
from urllib.parse import quote, urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from fastapi.responses import StreamingResponse
from fastmcp import Client
from pydantic import BaseModel, Field, ValidationError

from server.app.agent_memory.lifecycle import get_agent_memory_lifecycle
from server.app.auth.dependencies import require_admin, require_authenticated
from server.app.auth.job_principal import JobPrincipal, job_principal
from server.app.auth.models import AuthContext
from server.app.automation import jobs as job_repository
from server.app.automation import notifications, repository, schedules
from server.app.automation.calendar import next_fire
from server.app.automation.export import ExportResult, export_definition
from server.app.automation.idempotency import IdempotencyConflict, find_previous
from server.app.automation.job_schemas import (
    JobArtifact,
    JobDetail,
    JobEvent,
    JobList,
    JobSubmit,
)
from server.app.automation.schemas import (
    AutomationCatalog,
    CatalogEntry,
    DefinitionClone,
    DefinitionCreate,
    DefinitionDependency,
    DefinitionDetail,
    DefinitionKind,
    DefinitionRevision,
    DefinitionSummary,
    DefinitionUpdate,
    DefinitionValidationRequest,
    ValidationIssue,
    ValidationResult,
    parse_definition_spec,
)
from server.app.automation.validation import validate_definition
from server.app.core.mcp import mcp
from server.app.core.settings import settings
from server.app.database.config import require_core_pool
from server.app.database.sql import execute_sql

auth = APIRouter(prefix="/automation")

PageLimit = Annotated[int, Query(ge=1, le=200)]
PageOffset = Annotated[int, Query(ge=0)]


async def _with_principal(context: AuthContext, function, *args):
    principal = context.principal
    role = "admin" if "admin" in principal.roles else "member"
    token = job_principal.set(JobPrincipal(principal.user_id, role, principal.username, context.workspace_key))
    try:
        return await function(*args)
    finally:
        job_principal.reset(token)


class SchedulePreview(BaseModel):
    cron_expression: str = Field(min_length=1, max_length=255)
    timezone: str = Field(min_length=1, max_length=128)
    count: int = Field(default=5, ge=1, le=20)
    after: datetime | None = None


class ExportRequest(BaseModel):
    revision: int | None = Field(default=None, gt=0)
    partial: bool = False
    mcp_url: str = Field(default="https://example.invalid/mcp/", max_length=2048)


def _translate_repository_error(exc: Exception) -> HTTPException:
    if isinstance(exc, IdempotencyConflict):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, repository.DefinitionNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, repository.DefinitionConflictError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, repository.DefinitionReferenceError):
        return HTTPException(status_code=422, detail=str(exc))
    raise exc


def _translate_job_error(exc: Exception) -> HTTPException:
    if isinstance(exc, IdempotencyConflict):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, job_repository.JobNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, job_repository.JobConflictError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, job_repository.JobSubmissionError):
        return HTTPException(status_code=422, detail=str(exc))
    raise exc


@auth.get("/definitions", response_model=list[DefinitionSummary])
async def list_automation_definitions(
    context: AuthContext = Depends(require_authenticated),
    kind: DefinitionKind | None = None,
    enabled: bool | None = None,
    archived: bool = False,
    search: str | None = Query(default=None, max_length=255),
    limit: PageLimit = 100,
    offset: PageOffset = 0,
) -> list[DefinitionSummary]:
    is_admin = "admin" in context.principal.roles
    return await repository.list_definitions(
        kind=kind,
        include_archived=archived and is_admin,
        enabled=enabled if is_admin else True,
        search=search,
        limit=limit,
        offset=offset,
    )


@auth.post("/definitions", response_model=DefinitionDetail, status_code=status.HTTP_201_CREATED)
async def create_automation_definition(
    body: DefinitionCreate,
    context: AuthContext = Depends(require_admin),
    idempotency_key: str | None = Header(default=None, min_length=1, max_length=255),
) -> DefinitionDetail:
    if idempotency_key:
        try:
            previous = await find_previous(
                context.principal.user_id, "definition", idempotency_key, body.model_dump(mode="json", by_alias=True)
            )
            if previous:
                return await repository.get_definition(previous, include_archived=True)
        except Exception as exc:
            raise _translate_repository_error(exc) from None
    issues = await _with_principal(context, validate_definition, body.spec)
    if issues:
        raise HTTPException(status_code=422, detail=[issue.model_dump() for issue in issues])
    try:
        if idempotency_key:
            return await repository.create_definition(body, context.principal.user_id, idempotency_key=idempotency_key)
        return await repository.create_definition(body, context.principal.user_id)
    except Exception as exc:
        raise _translate_repository_error(exc) from None


@auth.get("/definitions/{definition_id}", response_model=DefinitionDetail)
async def get_automation_definition(
    definition_id: str,
    context: AuthContext = Depends(require_authenticated),
) -> DefinitionDetail:
    try:
        detail = await repository.get_definition(
            definition_id,
            include_archived="admin" in context.principal.roles,
        )
    except Exception as exc:
        raise _translate_repository_error(exc) from None
    if "admin" not in context.principal.roles and not detail.enabled:
        raise HTTPException(status_code=404, detail="Definition was not found")
    return detail


@auth.post("/definitions/{definition_id}/export", response_model=ExportResult)
async def export_automation_definition(
    definition_id: str, body: ExportRequest, context: AuthContext = Depends(require_authenticated)
) -> ExportResult:
    await get_automation_definition(definition_id, context)
    try:
        url = urlsplit(body.mcp_url)
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid MCP URL") from None
    if (
        url.scheme not in {"http", "https"}
        or not url.hostname
        or url.username
        or url.password
        or url.query
        or url.fragment
    ):
        raise HTTPException(
            status_code=422, detail="MCP URL must be an HTTP(S) URL without credentials, query, or fragment"
        )
    try:
        return await export_definition(
            definition_id,
            body.revision,
            partial=body.partial,
            mcp_url=body.mcp_url,
            is_admin="admin" in context.principal.roles,
        )
    except job_repository.JobSubmissionError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@auth.put("/definitions/{definition_id}", response_model=DefinitionDetail)
async def update_automation_definition(
    definition_id: str,
    body: DefinitionUpdate,
    context: AuthContext = Depends(require_admin),
) -> DefinitionDetail:
    issues = await _with_principal(context, validate_definition, body.spec)
    if issues:
        raise HTTPException(status_code=422, detail=[issue.model_dump() for issue in issues])
    try:
        return await repository.update_definition(definition_id, body, context.principal.user_id)
    except Exception as exc:
        raise _translate_repository_error(exc) from None


@auth.get("/definitions/{definition_id}/revisions", response_model=list[DefinitionRevision])
async def list_automation_definition_revisions(
    definition_id: str,
    context: AuthContext = Depends(require_authenticated),
    limit: PageLimit = 100,
    offset: PageOffset = 0,
) -> list[DefinitionRevision]:
    await get_automation_definition(definition_id, context)
    try:
        return await repository.list_revisions(definition_id, limit=limit, offset=offset)
    except Exception as exc:
        raise _translate_repository_error(exc) from None


@auth.get(
    "/definitions/{definition_id}/revisions/{revision}/dependencies",
    response_model=list[DefinitionDependency],
)
async def list_automation_definition_dependencies(
    definition_id: str,
    revision: int,
    context: AuthContext = Depends(require_authenticated),
) -> list[DefinitionDependency]:
    await get_automation_definition(definition_id, context)
    try:
        return await repository.list_dependencies(definition_id, revision)
    except Exception as exc:
        raise _translate_repository_error(exc) from None


@auth.post("/definitions/{definition_id}/validate", response_model=ValidationResult)
async def validate_automation_definition(
    definition_id: str,
    body: DefinitionValidationRequest,
    _context: AuthContext = Depends(require_admin),
) -> ValidationResult:
    del definition_id
    issues: list[ValidationIssue] = []
    try:
        spec = parse_definition_spec(body.spec)
        issues.extend(await _with_principal(_context, validate_definition, spec))
    except ValidationError as exc:
        issues.extend(
            ValidationIssue(field=".".join(str(part) for part in error["loc"]), message=error["msg"])
            for error in exc.errors()
        )
    return ValidationResult(valid=not issues, issues=tuple(issues))


@auth.post("/definitions/{definition_id}/clone", response_model=DefinitionDetail, status_code=201)
async def clone_automation_definition(
    definition_id: str,
    body: DefinitionClone,
    context: AuthContext = Depends(require_admin),
) -> DefinitionDetail:
    try:
        return await repository.clone_definition(definition_id, body.name, context.principal.user_id)
    except Exception as exc:
        raise _translate_repository_error(exc) from None


@auth.post("/definitions/{definition_id}/archive", response_model=DefinitionSummary)
async def archive_automation_definition(
    definition_id: str,
    context: AuthContext = Depends(require_admin),
) -> DefinitionSummary:
    try:
        return await repository.archive_definition(definition_id, context.principal.user_id)
    except Exception as exc:
        raise _translate_repository_error(exc) from None


def _safe_model_entries() -> tuple[CatalogEntry, ...]:
    return tuple(
        CatalogEntry(
            key=f"{model.provider}/{model.id}",
            name=model.id or "",
            available=bool(model.enabled and model.status == "available"),
            reason=None if model.enabled and model.status == "available" else str(model.status),
            metadata={"provider": model.provider, "type": model.type, "enabled": model.enabled},
        )
        for model in settings.model_configs
        if model.provider and model.id
    )


async def _safe_tool_entries() -> tuple[CatalogEntry, ...]:
    client = Client(mcp)
    async with client:
        tools = await client.list_tools()
    principal = job_principal.get()
    member_names = {tool.name for tool in tools}
    if principal is not None and principal.role == "admin":
        member = JobPrincipal(principal.user_id, "member", principal.username, principal.workspace)
        token = job_principal.set(member)
        try:
            async with Client(mcp) as member_client:
                member_names = {tool.name for tool in await member_client.list_tools()}
        finally:
            job_principal.reset(token)
    entries = []
    for tool in tools:
        payload = tool.model_dump(by_alias=True, mode="json")
        schema = payload.get("inputSchema", {})
        canonical = json.dumps(schema, separators=(",", ":"), sort_keys=True)
        entries.append(
            CatalogEntry(
                key=payload["name"],
                name=payload["name"],
                available=True,
                metadata={
                    "description": payload.get("description"),
                    "schema_hash": hashlib.sha256(canonical.encode()).hexdigest(),
                    "required_role": "member" if payload["name"] in member_names else "admin",
                },
            )
        )
    return tuple(entries)


def _safe_vector_entries() -> tuple[CatalogEntry, ...]:
    entries = []
    for database in settings.database_configs:
        if database.managed_by:
            continue
        for store in database.vector_stores:
            if not store.vector_store:
                continue
            entries.append(
                CatalogEntry(
                    key=f"{database.alias}/{store.vector_store}",
                    name=store.alias or store.vector_store,
                    available=bool(database.usable),
                    reason=None if database.usable else "Database is unavailable",
                    metadata={"database_alias": database.alias, "vector_store": store.vector_store},
                )
            )
    return tuple(entries)


def _safe_memory_entries() -> tuple[CatalogEntry, ...]:
    try:
        states = get_agent_memory_lifecycle().stores
    except RuntimeError:
        return ()
    return tuple(
        CatalogEntry(
            key=state.config.memory_store_id,
            name=state.config.alias,
            available=state.available,
            reason=state.unavailable_reason,
            metadata={"search_strategy": state.config.search_strategy},
        )
        for state in states
    )


@auth.get("/catalog", response_model=AutomationCatalog)
async def get_automation_catalog(
    _context: AuthContext = Depends(require_authenticated),
) -> AutomationCatalog:
    profiles = []
    for summary in await repository.list_definitions(kind="execution_profile", enabled=True, limit=200):
        detail = await repository.get_definition(summary.definition_id)
        spec = detail.revision.spec
        profiles.append(
            CatalogEntry(
                key=summary.definition_id,
                name=summary.name,
                available=True,
                metadata={"revision": summary.current_revision, "runner": getattr(spec, "runner", None)},
            )
        )
    return AutomationCatalog(
        models=_safe_model_entries(),
        tools=await _with_principal(_context, _safe_tool_entries),
        vector_stores=_safe_vector_entries(),
        memory_stores=_safe_memory_entries(),
        execution_profiles=tuple(profiles),
    )


@auth.post("/jobs", response_model=JobDetail, status_code=status.HTTP_202_ACCEPTED)
async def submit_automation_job(
    body: JobSubmit,
    context: AuthContext = Depends(require_authenticated),
    idempotency_key: str | None = Header(default=None, min_length=1, max_length=255),
) -> JobDetail:
    try:
        if idempotency_key:
            return await job_repository.submit_job(
                body, context.principal.user_id, context.principal.roles, idempotency_key=idempotency_key
            )
        return await job_repository.submit_job(body, context.principal.user_id, context.principal.roles)
    except Exception as exc:
        raise _translate_job_error(exc) from None


@auth.post("/schedules/preview", response_model=list[datetime])
async def preview_automation_schedule(
    body: SchedulePreview, context: AuthContext = Depends(require_authenticated)
) -> list[datetime]:
    del context
    result = []
    current = body.after
    try:
        async with require_core_pool().acquire() as conn:
            if current is None:
                clock = await execute_sql(conn, "SELECT SYS_EXTRACT_UTC(SYSTIMESTAMP) FROM dual", max_rows=1)
                if not clock:
                    raise RuntimeError("Database clock is unavailable")
                current = clock[0][0].replace(tzinfo=UTC)
            for _ in range(body.count):
                current = await next_fire(conn, body.cron_expression, body.timezone, current)
                result.append(current)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return result


@auth.get("/schedules", response_model=list[schedules.Schedule])
async def list_automation_schedules(
    context: AuthContext = Depends(require_authenticated),
    limit: PageLimit = 200,
    offset: PageOffset = 0,
    include_all: bool = True,
) -> list[schedules.Schedule]:
    return await schedules.list_schedules(
        context.principal.user_id,
        is_admin="admin" in context.principal.roles and include_all,
        limit=limit,
        offset=offset,
    )


@auth.post("/schedules", response_model=schedules.Schedule, status_code=status.HTTP_201_CREATED)
async def create_automation_schedule(
    body: schedules.ScheduleInput, context: AuthContext = Depends(require_authenticated)
) -> schedules.Schedule:
    try:
        return await schedules.save_schedule(body, context.principal.user_id, context.principal.roles)
    except (ValueError, job_repository.JobSubmissionError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@auth.get("/schedules/{schedule_id}", response_model=schedules.Schedule)
async def get_automation_schedule(
    schedule_id: UUID, context: AuthContext = Depends(require_authenticated)
) -> schedules.Schedule:
    try:
        return await schedules.get_schedule(
            schedule_id, context.principal.user_id, is_admin="admin" in context.principal.roles
        )
    except schedules.ScheduleNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None


@auth.put("/schedules/{schedule_id}", response_model=schedules.Schedule)
async def update_automation_schedule(
    schedule_id: UUID, body: schedules.ScheduleInput, context: AuthContext = Depends(require_authenticated)
) -> schedules.Schedule:
    try:
        return await schedules.save_schedule(
            body, context.principal.user_id, context.principal.roles, schedule_id=schedule_id
        )
    except schedules.ScheduleNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except (ValueError, job_repository.JobSubmissionError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@auth.delete("/schedules/{schedule_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_automation_schedule(
    schedule_id: UUID, context: AuthContext = Depends(require_authenticated)
) -> Response:
    try:
        await schedules.delete_schedule(
            schedule_id, context.principal.user_id, is_admin="admin" in context.principal.roles
        )
    except schedules.ScheduleNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@auth.get("/notifications", response_model=notifications.NotificationList)
async def list_automation_notifications(
    include_all: bool = False,
    context: AuthContext = Depends(require_authenticated),
    limit: PageLimit = 200,
    offset: PageOffset = 0,
) -> notifications.NotificationList:
    try:
        return await notifications.list_notifications(
            context.principal.user_id,
            is_admin="admin" in context.principal.roles,
            include_all=include_all,
            limit=limit,
            offset=offset,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None


@auth.post("/notifications/{notification_id}/read")
async def mark_automation_notification_read(
    notification_id: UUID,
    context: AuthContext = Depends(require_authenticated),
) -> dict[str, bool]:
    try:
        await notifications.mark_read(
            notification_id, context.principal.user_id, is_admin="admin" in context.principal.roles
        )
    except notifications.NotificationNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    return {"read": True}


@auth.get("/jobs", response_model=JobList)
async def list_automation_jobs(
    context: AuthContext = Depends(require_authenticated),
    limit: PageLimit = 100,
    offset: PageOffset = 0,
    include_all: bool = True,
) -> JobList:
    return await job_repository.list_jobs(
        context.principal.user_id,
        is_admin="admin" in context.principal.roles and include_all,
        limit=limit,
        offset=offset,
    )


@auth.get("/jobs/{job_id}", response_model=JobDetail)
async def get_automation_job(
    job_id: UUID,
    context: AuthContext = Depends(require_authenticated),
    detail_limit: PageLimit = 200,
    steps_offset: PageOffset = 0,
    attempts_offset: PageOffset = 0,
    evaluations_offset: PageOffset = 0,
) -> JobDetail:
    try:
        return await job_repository.get_job(
            job_id,
            context.principal.user_id,
            is_admin="admin" in context.principal.roles,
            detail_limit=detail_limit,
            steps_offset=steps_offset,
            attempts_offset=attempts_offset,
            evaluations_offset=evaluations_offset,
        )
    except Exception as exc:
        raise _translate_job_error(exc) from None


@auth.post("/jobs/{job_id}/cancel", response_model=JobDetail)
async def cancel_automation_job(
    job_id: UUID,
    context: AuthContext = Depends(require_authenticated),
) -> JobDetail:
    try:
        return await job_repository.cancel_job(
            job_id,
            context.principal.user_id,
            is_admin="admin" in context.principal.roles,
        )
    except Exception as exc:
        raise _translate_job_error(exc) from None


@auth.post("/jobs/{job_id}/rerun", response_model=JobDetail, status_code=status.HTTP_202_ACCEPTED)
async def rerun_automation_job(
    job_id: UUID,
    context: AuthContext = Depends(require_authenticated),
    use_current_revision: bool = False,
) -> JobDetail:
    try:
        return await job_repository.rerun_job(
            job_id,
            context.principal.user_id,
            context.principal.roles,
            use_current_revision=use_current_revision,
        )
    except Exception as exc:
        raise _translate_job_error(exc) from None


@auth.get("/jobs/{job_id}/events", response_model=tuple[JobEvent, ...])
async def list_automation_job_events(
    job_id: UUID,
    context: AuthContext = Depends(require_authenticated),
    after: int = Query(default=0, ge=0),
    limit: PageLimit = 200,
) -> tuple[JobEvent, ...]:
    try:
        return await job_repository.list_events(
            job_id,
            context.principal.user_id,
            is_admin="admin" in context.principal.roles,
            after=after,
            limit=limit,
        )
    except Exception as exc:
        raise _translate_job_error(exc) from None


@auth.get("/jobs/{job_id}/events/stream", response_class=StreamingResponse)
async def stream_automation_job_events(
    job_id: UUID,
    context: AuthContext = Depends(require_authenticated),
    after: int = Query(default=0, ge=0),
) -> StreamingResponse:
    is_admin = "admin" in context.principal.roles
    try:
        await job_repository.get_job(job_id, context.principal.user_id, is_admin=is_admin)
    except Exception as exc:
        raise _translate_job_error(exc) from None

    async def event_stream():
        cursor = after
        while True:
            events = await job_repository.list_events(
                job_id,
                context.principal.user_id,
                is_admin=is_admin,
                after=cursor,
                limit=200,
            )
            for event in events:
                cursor = event.event_sequence
                data = event.model_dump_json()
                yield f"id: {cursor}\nevent: {event.event_type}\ndata: {data}\n\n"
            detail = await job_repository.get_job(job_id, context.principal.user_id, is_admin=is_admin)
            if detail.status in {"SUCCEEDED", "FAILED", "CANCELLED"} and not events:
                return
            await asyncio.sleep(1)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@auth.get("/jobs/{job_id}/artifacts", response_model=tuple[JobArtifact, ...])
async def list_automation_job_artifacts(
    job_id: UUID,
    context: AuthContext = Depends(require_authenticated),
    limit: PageLimit = 200,
    offset: PageOffset = 0,
) -> tuple[JobArtifact, ...]:
    try:
        return await job_repository.list_artifacts(
            job_id,
            context.principal.user_id,
            is_admin="admin" in context.principal.roles,
            limit=limit,
            offset=offset,
        )
    except Exception as exc:
        raise _translate_job_error(exc) from None


@auth.get("/artifacts/{artifact_id}", response_class=StreamingResponse)
async def get_automation_artifact(
    artifact_id: UUID,
    context: AuthContext = Depends(require_authenticated),
) -> StreamingResponse:
    try:
        artifact = await job_repository.get_artifact(
            artifact_id,
            context.principal.user_id,
            is_admin="admin" in context.principal.roles,
        )
    except Exception as exc:
        raise _translate_job_error(exc) from None
    data = artifact.content.encode("utf-8")
    return StreamingResponse(
        (data[index : index + 65_536] for index in range(0, len(data), 65_536)),
        media_type=artifact.media_type,
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(artifact.name, safe='')}"},
    )
