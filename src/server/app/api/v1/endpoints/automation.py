"""Authenticated automation definition and catalog endpoints."""

import hashlib
import json
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastmcp import Client
from pydantic import ValidationError

from server.app.agent_memory.lifecycle import get_agent_memory_lifecycle
from server.app.auth.dependencies import require_admin, require_authenticated
from server.app.auth.models import AuthContext
from server.app.automation import repository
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

auth = APIRouter(prefix="/automation")

PageLimit = Annotated[int, Query(ge=1, le=200)]
PageOffset = Annotated[int, Query(ge=0)]


def _translate_repository_error(exc: Exception) -> HTTPException:
    if isinstance(exc, repository.DefinitionNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, repository.DefinitionConflictError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, repository.DefinitionReferenceError):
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
) -> DefinitionDetail:
    issues = await validate_definition(body.spec)
    if issues:
        raise HTTPException(status_code=422, detail=[issue.model_dump() for issue in issues])
    try:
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


@auth.put("/definitions/{definition_id}", response_model=DefinitionDetail)
async def update_automation_definition(
    definition_id: str,
    body: DefinitionUpdate,
    context: AuthContext = Depends(require_admin),
) -> DefinitionDetail:
    issues = await validate_definition(body.spec)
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
        issues.extend(await validate_definition(spec))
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
        tools=await _safe_tool_entries(),
        vector_stores=_safe_vector_entries(),
        memory_stores=_safe_memory_entries(),
        execution_profiles=tuple(profiles),
    )
