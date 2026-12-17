"""Transactional CORE repository for immutable automation definitions."""

from uuid import UUID, uuid4

import oracledb

from server.app.database.config import require_core_pool
from server.app.database.sql import execute_sql

from .schemas import (
    DefinitionCreate,
    DefinitionDependency,
    DefinitionDetail,
    DefinitionKind,
    DefinitionRevision,
    DefinitionSpec,
    DefinitionSummary,
    DefinitionUpdate,
    PipelineDefinition,
    TaskDefinition,
    canonical_spec_hash,
    definition_dependencies,
    generate_definition_id,
    parse_definition_spec,
)


class DefinitionNotFoundError(LookupError):
    """Raised when a requested definition or revision is unavailable."""


class DefinitionConflictError(RuntimeError):
    """Raised for duplicate names or optimistic revision conflicts."""


class DefinitionReferenceError(ValueError):
    """Raised when a definition references an invalid exact revision."""


_SUMMARY_COLUMNS = (
    "definition_id, kind, name, description, current_revision, enabled, archived, "
    "created_by, updated_by, created, updated"
)


def _qualified_summary_columns(alias: str) -> str:
    return ", ".join(f"{alias}.{column.strip()}" for column in _SUMMARY_COLUMNS.split(","))


def _optional_uuid(value) -> UUID | None:
    return UUID(bytes=bytes(value)) if value is not None else None


def _summary(row: tuple) -> DefinitionSummary:
    return DefinitionSummary(
        definition_id=row[0],
        kind=row[1],
        name=row[2],
        description=row[3],
        current_revision=int(row[4]),
        enabled=bool(row[5]),
        archived=bool(row[6]),
        created_by=_optional_uuid(row[7]),
        updated_by=_optional_uuid(row[8]),
        created=row[9],
        updated=row[10],
    )


def _revision(row: tuple) -> DefinitionRevision:
    spec = parse_definition_spec(row[3])
    return DefinitionRevision(
        definition_id=row[0],
        revision=int(row[1]),
        schema_version=int(row[2]),
        spec=spec,
        content_hash=row[4],
        created=row[5],
    )


async def _require_unique_name(
    conn: oracledb.AsyncConnection,
    kind: DefinitionKind,
    name: str,
    *,
    exclude_definition_id: str | None = None,
) -> None:
    sql = "SELECT definition_id FROM aio_definitions WHERE kind = :kind AND UPPER(name) = UPPER(:name)"
    binds = {"kind": kind, "name": name}
    if exclude_definition_id is not None:
        sql += " AND definition_id <> :definition_id"
        binds["definition_id"] = exclude_definition_id
    rows = await execute_sql(conn, sql, binds=binds, max_rows=1)
    if rows:
        raise DefinitionConflictError(f"A {kind} definition named {name!r} already exists")


async def _validate_dependencies(conn: oracledb.AsyncConnection, spec: DefinitionSpec) -> None:
    pipeline_tasks: dict[str, TaskDefinition] = {}
    pipeline_nodes = iter(spec.nodes) if isinstance(spec, PipelineDefinition) else iter(())
    for reference, expected_kind, relation in definition_dependencies(spec):
        rows = await execute_sql(
            conn,
            """
            SELECT d.kind, d.enabled, d.archived, r.spec
              FROM aio_definitions d
              JOIN aio_definition_revisions r
                ON r.definition_id = d.definition_id
               AND r.revision = :revision
             WHERE d.definition_id = :definition_id
            """,
            binds={"definition_id": reference.definition_id, "revision": reference.revision},
            max_rows=1,
        )
        if not rows:
            raise DefinitionReferenceError(
                f"{relation} references missing definition revision {reference.definition_id}@{reference.revision}"
            )
        kind, enabled, archived, dependency_spec = rows[0]
        if kind != expected_kind:
            raise DefinitionReferenceError(f"{relation} requires {expected_kind}, found {kind}")
        if archived or not enabled:
            raise DefinitionReferenceError(f"{relation} references a disabled or archived definition")
        if isinstance(spec, PipelineDefinition) and relation.startswith("node:"):
            task_spec = parse_definition_spec(dependency_spec)
            if not isinstance(task_spec, TaskDefinition):
                raise DefinitionReferenceError(f"{relation} does not contain a task specification")
            node = next(pipeline_nodes)
            pipeline_tasks[node.name] = task_spec
    if isinstance(spec, PipelineDefinition):
        _validate_pipeline_contract(spec, pipeline_tasks)


def _schema_property(schema: dict, name: str, field: str) -> dict:
    value = schema.get("properties", {}).get(name)
    if not isinstance(value, dict):
        raise DefinitionReferenceError(f"{field} references unknown field {name!r}")
    return value


def _validate_pipeline_contract(spec: PipelineDefinition, tasks: dict[str, TaskDefinition]) -> None:
    """Validate exact task input/output mappings for one pipeline revision."""
    mapped_inputs: dict[str, set[str]] = {node.name: set() for node in spec.nodes}
    for edge in spec.edges:
        source_schema = spec.input_schema if edge.source == "$input" else tasks[edge.source].output_schema
        source_property = _schema_property(source_schema, edge.source_output, f"edge source {edge.source}")
        target_property = _schema_property(
            tasks[edge.target].input_schema,
            edge.target_input,
            f"edge target {edge.target}",
        )
        source_type = source_property.get("type")
        target_type = target_property.get("type")
        if source_type and target_type and source_type != target_type:
            raise DefinitionReferenceError(
                f"edge {edge.source}.{edge.source_output} type {source_type!r} is incompatible with "
                f"{edge.target}.{edge.target_input} type {target_type!r}"
            )
        mapped_inputs[edge.target].add(edge.target_input)

    for node in spec.nodes:
        required = set(tasks[node.name].input_schema.get("required", []))
        missing = sorted(required - mapped_inputs[node.name])
        if missing:
            raise DefinitionReferenceError(
                f"node {node.name} is missing mappings for required inputs: {', '.join(missing)}"
            )

    for output_name, mapping in spec.outputs.items():
        node_name, _separator, field = mapping.partition(".")
        _schema_property(tasks[node_name].output_schema, field, f"pipeline output {output_name}")


async def validate_dependencies(spec: DefinitionSpec) -> None:
    """Validate every exact-revision dependency against current CORE state."""
    pool = require_core_pool()
    async with pool.acquire() as conn:
        await _validate_dependencies(conn, spec)


async def _insert_revision(
    conn: oracledb.AsyncConnection,
    definition_id: str,
    revision: int,
    spec: DefinitionSpec,
) -> None:
    await execute_sql(
        conn,
        """
        INSERT INTO aio_definition_revisions
            (definition_id, revision, schema_version, spec, content_hash)
        VALUES
            (:definition_id, :revision, :schema_version, :spec, :content_hash)
        """,
        binds={
            "definition_id": definition_id,
            "revision": revision,
            "schema_version": spec.schema_version,
            "spec": spec.model_dump(mode="json", exclude_none=True, by_alias=True),
            "content_hash": canonical_spec_hash(spec),
        },
        input_sizes={"spec": oracledb.DB_TYPE_JSON},
        ignored_error_codes=frozenset(),
    )
    for reference, _kind, relation in definition_dependencies(spec):
        await execute_sql(
            conn,
            """
            INSERT INTO aio_definition_dependencies
                (owner_definition_id, owner_revision, dependency_definition_id, dependency_revision, relation)
            VALUES
                (:owner_definition_id, :owner_revision, :dependency_definition_id, :dependency_revision, :relation)
            """,
            binds={
                "owner_definition_id": definition_id,
                "owner_revision": revision,
                "dependency_definition_id": reference.definition_id,
                "dependency_revision": reference.revision,
                "relation": relation,
            },
            ignored_error_codes=frozenset(),
        )


async def create_definition(
    body: DefinitionCreate,
    actor: UUID | None,
    *,
    definition_id: str | None = None,
    idempotency_key: str | None = None,
) -> DefinitionDetail:
    """Create an envelope and its first immutable revision atomically."""
    pool = require_core_pool()
    spec = body.spec
    definition_id = definition_id or generate_definition_id(spec.kind, uuid4())
    async with pool.acquire() as conn:
        previous_autocommit = conn.autocommit
        conn.autocommit = False
        try:
            if idempotency_key is not None:
                if actor is None:
                    raise ValueError("Idempotency keys require an authenticated actor")
                from .idempotency import reserve  # noqa: PLC0415

                prior_id = await reserve(
                    conn,
                    actor,
                    "definition",
                    idempotency_key,
                    body.model_dump(mode="json", by_alias=True),
                    definition_id,
                )
                if prior_id != definition_id:
                    await conn.rollback()
                    return await get_definition(prior_id, include_archived=True)
            await _require_unique_name(conn, spec.kind, body.name)
            await _validate_dependencies(conn, spec)
            actor_bytes = actor.bytes if actor is not None else None
            await execute_sql(
                conn,
                """
                INSERT INTO aio_definitions
                    (definition_id, kind, name, description, current_revision, enabled, archived,
                     created_by, updated_by)
                VALUES
                    (:definition_id, :kind, :name, :description, 1, :enabled, FALSE,
                     :created_by, :updated_by)
                """,
                binds={
                    "definition_id": definition_id,
                    "kind": spec.kind,
                    "name": body.name,
                    "description": body.description,
                    "enabled": body.enabled,
                    "created_by": actor_bytes,
                    "updated_by": actor_bytes,
                },
                ignored_error_codes=frozenset(),
            )
            await _insert_revision(conn, definition_id, 1, spec)
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise
        finally:
            conn.autocommit = previous_autocommit
    return await get_definition(definition_id, include_archived=True)


async def update_definition(definition_id: str, body: DefinitionUpdate, actor: UUID) -> DefinitionDetail:
    """Append a revision and advance current_revision with optimistic concurrency."""
    pool = require_core_pool()
    spec = body.spec
    async with pool.acquire() as conn:
        previous_autocommit = conn.autocommit
        conn.autocommit = False
        try:
            rows = await execute_sql(
                conn,
                "SELECT kind, current_revision, archived FROM aio_definitions "
                "WHERE definition_id = :definition_id FOR UPDATE",
                binds={"definition_id": definition_id},
                max_rows=1,
            )
            if not rows:
                raise DefinitionNotFoundError("Definition was not found")
            kind, current_revision, archived = rows[0]
            if archived:
                raise DefinitionConflictError("Archived definitions cannot be updated")
            if int(current_revision) != body.observed_revision:
                raise DefinitionConflictError(
                    f"Definition changed from revision {body.observed_revision} to {current_revision}"
                )
            if kind != spec.kind:
                raise DefinitionReferenceError("Definition kind cannot change")
            await _require_unique_name(conn, spec.kind, body.name, exclude_definition_id=definition_id)
            await _validate_dependencies(conn, spec)
            next_revision = body.observed_revision + 1
            await _insert_revision(conn, definition_id, next_revision, spec)
            await execute_sql(
                conn,
                """
                UPDATE aio_definitions
                   SET name = :name,
                       description = :description,
                       current_revision = :next_revision,
                       enabled = :enabled,
                       updated_by = :updated_by,
                       updated = SYSTIMESTAMP
                 WHERE definition_id = :definition_id
                   AND current_revision = :observed_revision
                """,
                binds={
                    "name": body.name,
                    "description": body.description,
                    "next_revision": next_revision,
                    "enabled": body.enabled,
                    "updated_by": actor.bytes,
                    "definition_id": definition_id,
                    "observed_revision": body.observed_revision,
                },
                ignored_error_codes=frozenset(),
            )
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise
        finally:
            conn.autocommit = previous_autocommit
    return await get_definition(definition_id, include_archived=True)


async def list_definitions(
    *,
    kind: DefinitionKind | None = None,
    include_archived: bool = False,
    enabled: bool | None = None,
    search: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[DefinitionSummary]:
    pool = require_core_pool()
    clauses = [] if include_archived else ["archived = FALSE"]
    binds: dict = {}
    if kind is not None:
        clauses.append("kind = :kind")
        binds["kind"] = kind
    if enabled is not None:
        clauses.append("enabled = :enabled")
        binds["enabled"] = enabled
    if search:
        clauses.append("(UPPER(name) LIKE UPPER(:search) OR UPPER(description) LIKE UPPER(:search))")
        binds["search"] = f"%{search}%"
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    async with pool.acquire() as conn:
        rows = await execute_sql(
            conn,
            f"SELECT {_SUMMARY_COLUMNS} FROM aio_definitions{where} ORDER BY kind, name, definition_id "
            f"OFFSET {offset} ROWS FETCH NEXT {limit} ROWS ONLY",
            binds=binds or None,
        )
    return [_summary(row) for row in rows or []]


async def get_definition(definition_id: str, *, include_archived: bool = False) -> DefinitionDetail:
    pool = require_core_pool()
    archived_clause = "" if include_archived else " AND d.archived = FALSE"
    async with pool.acquire() as conn:
        rows = await execute_sql(
            conn,
            f"""
            SELECT {_qualified_summary_columns("d")},
                   r.definition_id, r.revision, r.schema_version, r.spec, r.content_hash, r.created
              FROM aio_definitions d
              JOIN aio_definition_revisions r
                ON r.definition_id = d.definition_id
               AND r.revision = d.current_revision
             WHERE d.definition_id = :definition_id{archived_clause}
            """,
            binds={"definition_id": definition_id},
            max_rows=1,
        )
    if not rows:
        raise DefinitionNotFoundError("Definition was not found")
    summary = _summary(rows[0][:11])
    return DefinitionDetail(**summary.model_dump(), revision=_revision(rows[0][11:]))


async def list_revisions(
    definition_id: str,
    *,
    limit: int = 100,
    offset: int = 0,
) -> list[DefinitionRevision]:
    pool = require_core_pool()
    async with pool.acquire() as conn:
        exists = await execute_sql(
            conn,
            "SELECT 1 FROM aio_definitions WHERE definition_id = :definition_id",
            binds={"definition_id": definition_id},
            max_rows=1,
        )
        if not exists:
            raise DefinitionNotFoundError("Definition was not found")
        rows = await execute_sql(
            conn,
            "SELECT definition_id, revision, schema_version, spec, content_hash, created "
            "FROM aio_definition_revisions WHERE definition_id = :definition_id ORDER BY revision DESC "
            f"OFFSET {offset} ROWS FETCH NEXT {limit} ROWS ONLY",
            binds={"definition_id": definition_id},
        )
    return [_revision(row) for row in rows or []]


async def list_dependencies(definition_id: str, revision: int) -> list[DefinitionDependency]:
    pool = require_core_pool()
    async with pool.acquire() as conn:
        exists = await execute_sql(
            conn,
            "SELECT 1 FROM aio_definition_revisions WHERE definition_id = :definition_id AND revision = :revision",
            binds={"definition_id": definition_id, "revision": revision},
            max_rows=1,
        )
        if not exists:
            raise DefinitionNotFoundError("Definition revision was not found")
        rows = await execute_sql(
            conn,
            """
            SELECT owner_definition_id, owner_revision, dependency_definition_id, dependency_revision, relation
              FROM aio_definition_dependencies
             WHERE owner_definition_id = :definition_id
               AND owner_revision = :revision
             ORDER BY relation, dependency_definition_id, dependency_revision
            """,
            binds={"definition_id": definition_id, "revision": revision},
        )
    return [
        DefinitionDependency(
            owner_definition_id=row[0],
            owner_revision=int(row[1]),
            dependency_definition_id=row[2],
            dependency_revision=int(row[3]),
            relation=row[4],
        )
        for row in rows or []
    ]


async def archive_definition(definition_id: str, actor: UUID) -> DefinitionSummary:
    pool = require_core_pool()
    async with pool.acquire() as conn:
        previous_autocommit = conn.autocommit
        conn.autocommit = False
        try:
            rows = await execute_sql(
                conn,
                f"SELECT {_SUMMARY_COLUMNS} FROM aio_definitions WHERE definition_id = :definition_id FOR UPDATE",
                binds={"definition_id": definition_id},
                max_rows=1,
            )
            if not rows:
                raise DefinitionNotFoundError("Definition was not found")
            if not rows[0][6]:
                await execute_sql(
                    conn,
                    "UPDATE aio_definitions SET archived = TRUE, enabled = FALSE, updated_by = :actor, "
                    "updated = SYSTIMESTAMP WHERE definition_id = :definition_id",
                    binds={"actor": actor.bytes, "definition_id": definition_id},
                    ignored_error_codes=frozenset(),
                )
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise
        finally:
            conn.autocommit = previous_autocommit
    detail = await get_definition(definition_id, include_archived=True)
    return DefinitionSummary.model_validate(detail.model_dump(exclude={"revision"}))


async def clone_definition(definition_id: str, name: str, actor: UUID) -> DefinitionDetail:
    source = await get_definition(definition_id, include_archived=True)
    return await create_definition(
        DefinitionCreate(name=name, description=source.description, spec=source.revision.spec, enabled=True),
        actor,
    )
