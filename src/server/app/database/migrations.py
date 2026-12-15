"""
Copyright (c) 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.

Ordered, checksum-verified CORE schema migrations.
"""

import asyncio
import hashlib
import json
import time
from dataclasses import dataclass
from uuid import uuid4

import oracledb

from .sql import execute_sql

_STRICT_DDL_ERROR_CODES = frozenset()
_MIGRATION_LOCK_TIMEOUT_SECONDS = 60
_MIGRATION_LOCK_LEASE_SECONDS = 90
_MIGRATION_LOCK_POLL_SECONDS = 0.25

MIGRATION_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS aio_schema_migrations (
    version     NUMBER(9) NOT NULL,
    name        VARCHAR2(255) NOT NULL,
    applied_at  TIMESTAMP(9) WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL,
    checksum    VARCHAR2(64) NOT NULL,
    CONSTRAINT aio_schema_migrations_pk PRIMARY KEY (version),
    CONSTRAINT aio_schema_migrations_name_uq UNIQUE (name)
)
"""

MIGRATION_LOCK_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS aio_schema_migration_lock (
    lock_id     NUMBER(1) NOT NULL,
    owner       VARCHAR2(64) NOT NULL,
    expires_at  TIMESTAMP(9) WITH TIME ZONE NOT NULL,
    CONSTRAINT aio_schema_migration_lock_pk PRIMARY KEY (lock_id),
    CONSTRAINT aio_schema_migration_lock_singleton_ck CHECK (lock_id = 1)
)
"""

_REFRESH_MIGRATION_LOCK = f"""
DECLARE
BEGIN
    UPDATE aio_schema_migration_lock
       SET expires_at = SYSTIMESTAMP + INTERVAL '{_MIGRATION_LOCK_LEASE_SECONDS}' SECOND
     WHERE lock_id = 1
       AND owner = :owner;
    IF SQL%ROWCOUNT = 0 THEN
        RAISE_APPLICATION_ERROR(-20001, 'CORE schema migration lock ownership was lost');
    END IF;
END;
"""


class SchemaMigrationError(RuntimeError):
    """Raised when the registered migrations do not match CORE state."""


@dataclass(frozen=True)
class SchemaMigration:
    """One immutable, ordered CORE schema migration."""

    version: int
    name: str
    statements: tuple[str, ...] = ()
    required_tables: frozenset[str] = frozenset()
    required_indexes: frozenset[str] = frozenset()

    @property
    def checksum(self) -> str:
        """Return a stable digest of every declarative migration input."""
        payload = {
            "version": self.version,
            "name": self.name,
            "statements": self.statements,
            "required_tables": sorted(self.required_tables),
            "required_indexes": sorted(self.required_indexes),
        }
        canonical = json.dumps(payload, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
        return hashlib.sha256(canonical.encode()).hexdigest()


_BASELINE_TABLES = frozenset(
    {
        "AIO_SETTINGS",
        "AIO_TESTSETS",
        "AIO_TESTSET_QA",
        "AIO_EVALUATIONS",
        "AIO_EMBED_JOBS",
        "AIO_AUTH_AUTHORITY",
        "AIO_USERS",
        "AIO_AUTH_SESSIONS",
        "AIO_AUTH_AUDIT",
        "AIO_MEMORY_STORES",
        "AIO_MEMORY_ACTIVE_THREADS",
        "AIO_MEMORY_PENDING_TURNS",
    }
)

_BASELINE_INDEXES = frozenset(
    {
        "AIO_EMBED_JOBS_CLIENT_IX",
        "AIO_EMBED_JOBS_STATUS_IX",
        "AIO_EMBED_JOBS_TARGET_DB_IX",
        "AIO_AUTH_SESSIONS_USER_IX",
        "AIO_AUTH_SESSIONS_EXPIRY_IX",
        "AIO_AUTH_AUDIT_USER_IX",
        "AIO_MEMORY_STORES_CREATOR_IX",
        "AIO_MEMORY_ACTIVE_THREADS_STORE_IX",
        "AIO_MEMORY_PENDING_TURNS_OWNER_IX",
    }
)

_DEFINITION_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS aio_definitions (
        definition_id    VARCHAR2(64) NOT NULL,
        kind             VARCHAR2(32) NOT NULL,
        name             VARCHAR2(255) NOT NULL,
        description      VARCHAR2(2000),
        current_revision NUMBER(9) NOT NULL,
        enabled          BOOLEAN DEFAULT TRUE NOT NULL,
        archived         BOOLEAN DEFAULT FALSE NOT NULL,
        created          TIMESTAMP(9) WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL,
        updated          TIMESTAMP(9) WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL,
        CONSTRAINT aio_definitions_pk PRIMARY KEY (definition_id),
        CONSTRAINT aio_definitions_revision_ck CHECK (current_revision > 0),
        CONSTRAINT aio_definitions_kind_ck CHECK (
            kind IN ('agent', 'task', 'pipeline', 'skill', 'guardrail', 'evaluation', 'execution_profile')
        )
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS aio_definition_revisions (
        definition_id VARCHAR2(64) NOT NULL,
        revision      NUMBER(9) NOT NULL,
        schema_version NUMBER(9) NOT NULL,
        spec          JSON NOT NULL,
        content_hash  VARCHAR2(64) NOT NULL,
        created       TIMESTAMP(9) WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL,
        CONSTRAINT aio_definition_revisions_pk PRIMARY KEY (definition_id, revision),
        CONSTRAINT aio_definition_revisions_definition_fk FOREIGN KEY (definition_id)
            REFERENCES aio_definitions(definition_id) ON DELETE CASCADE,
        CONSTRAINT aio_definition_revisions_revision_ck CHECK (revision > 0),
        CONSTRAINT aio_definition_revisions_schema_ck CHECK (schema_version > 0)
    )
    """,
    """
    DECLARE
        l_count PLS_INTEGER;
    BEGIN
        SELECT COUNT(*) INTO l_count
          FROM user_constraints
         WHERE constraint_name = 'AIO_DEFINITIONS_CURRENT_FK';
        IF l_count = 0 THEN
            EXECUTE IMMEDIATE
                'ALTER TABLE aio_definitions ADD CONSTRAINT aio_definitions_current_fk ' ||
                'FOREIGN KEY (definition_id, current_revision) ' ||
                'REFERENCES aio_definition_revisions(definition_id, revision) ' ||
                'DEFERRABLE INITIALLY DEFERRED';
        END IF;
    END;
    """,
    """
    CREATE TABLE IF NOT EXISTS aio_definition_dependencies (
        owner_definition_id      VARCHAR2(64) NOT NULL,
        owner_revision           NUMBER(9) NOT NULL,
        dependency_definition_id VARCHAR2(64) NOT NULL,
        dependency_revision      NUMBER(9) NOT NULL,
        relation                 VARCHAR2(32) NOT NULL,
        CONSTRAINT aio_definition_dependencies_pk PRIMARY KEY (
            owner_definition_id, owner_revision,
            dependency_definition_id, dependency_revision, relation
        ),
        CONSTRAINT aio_definition_dependencies_owner_fk
            FOREIGN KEY (owner_definition_id, owner_revision)
            REFERENCES aio_definition_revisions(definition_id, revision) ON DELETE CASCADE,
        CONSTRAINT aio_definition_dependencies_target_fk
            FOREIGN KEY (dependency_definition_id, dependency_revision)
            REFERENCES aio_definition_revisions(definition_id, revision)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS aio_definitions_lookup_ix
        ON aio_definitions (kind, archived, enabled, name)
    """,
    """
    CREATE INDEX IF NOT EXISTS aio_definition_dependencies_target_ix
        ON aio_definition_dependencies (dependency_definition_id, dependency_revision)
    """,
)

_DEFINITION_ACTOR_STATEMENTS = (
    """
    DECLARE
        l_count PLS_INTEGER;
    BEGIN
        SELECT COUNT(*) INTO l_count
          FROM user_tab_columns
         WHERE table_name = 'AIO_DEFINITIONS'
           AND column_name = 'CREATED_BY';
        IF l_count = 0 THEN
            EXECUTE IMMEDIATE 'ALTER TABLE aio_definitions ADD created_by RAW(16)';
        END IF;

        SELECT COUNT(*) INTO l_count
          FROM user_tab_columns
         WHERE table_name = 'AIO_DEFINITIONS'
           AND column_name = 'UPDATED_BY';
        IF l_count = 0 THEN
            EXECUTE IMMEDIATE 'ALTER TABLE aio_definitions ADD updated_by RAW(16)';
        END IF;

        SELECT COUNT(*) INTO l_count
          FROM user_constraints
         WHERE constraint_name = 'AIO_DEFINITIONS_CREATED_BY_FK';
        IF l_count = 0 THEN
            EXECUTE IMMEDIATE
                'ALTER TABLE aio_definitions ADD CONSTRAINT aio_definitions_created_by_fk ' ||
                'FOREIGN KEY (created_by) REFERENCES aio_users(user_id) ON DELETE SET NULL';
        END IF;

        SELECT COUNT(*) INTO l_count
          FROM user_constraints
         WHERE constraint_name = 'AIO_DEFINITIONS_UPDATED_BY_FK';
        IF l_count = 0 THEN
            EXECUTE IMMEDIATE
                'ALTER TABLE aio_definitions ADD CONSTRAINT aio_definitions_updated_by_fk ' ||
                'FOREIGN KEY (updated_by) REFERENCES aio_users(user_id) ON DELETE SET NULL';
        END IF;
    END;
    """,
    """
    CREATE INDEX IF NOT EXISTS aio_definitions_created_by_ix
        ON aio_definitions (created_by)
    """,
)

MIGRATIONS = (
    SchemaMigration(
        version=1,
        name="baseline_core_schema",
        required_tables=_BASELINE_TABLES,
        required_indexes=_BASELINE_INDEXES,
    ),
    SchemaMigration(
        version=2,
        name="versioned_definition_registry",
        statements=_DEFINITION_STATEMENTS,
        required_tables=frozenset({"AIO_DEFINITIONS", "AIO_DEFINITION_REVISIONS", "AIO_DEFINITION_DEPENDENCIES"}),
        required_indexes=frozenset({"AIO_DEFINITIONS_LOOKUP_IX", "AIO_DEFINITION_DEPENDENCIES_TARGET_IX"}),
    ),
    SchemaMigration(
        version=3,
        name="definition_actor_audit",
        statements=_DEFINITION_ACTOR_STATEMENTS,
        required_tables=frozenset({"AIO_DEFINITIONS"}),
        required_indexes=frozenset({"AIO_DEFINITIONS_CREATED_BY_IX"}),
    ),
)


def _catalog_query(object_type: str, names: frozenset[str]) -> str:
    quoted_names = ", ".join(f"'{name}'" for name in sorted(names))
    catalog = {"table": "user_tables", "index": "user_indexes"}[object_type]
    return f"SELECT {object_type}_name FROM {catalog} WHERE {object_type}_name IN ({quoted_names})"


async def _verify_postconditions(conn: oracledb.AsyncConnection, migration: SchemaMigration) -> None:
    table_rows = await execute_sql(
        conn,
        _catalog_query("table", migration.required_tables),
        ignored_error_codes=_STRICT_DDL_ERROR_CODES,
    )
    index_rows = await execute_sql(
        conn,
        _catalog_query("index", migration.required_indexes),
        ignored_error_codes=_STRICT_DDL_ERROR_CODES,
    )
    present_tables = {row[0].upper() for row in table_rows or []}
    present_indexes = {row[0].upper() for row in index_rows or []}
    missing = sorted((migration.required_tables - present_tables) | (migration.required_indexes - present_indexes))
    if missing:
        raise SchemaMigrationError(
            f"CORE schema migration {migration.version} ({migration.name}) is incomplete; missing {', '.join(missing)}"
        )


def _validate_registry(migrations: tuple[SchemaMigration, ...]) -> None:
    versions = [migration.version for migration in migrations]
    names = [migration.name for migration in migrations]
    if versions != list(range(1, len(migrations) + 1)):
        raise SchemaMigrationError("CORE schema migration versions must be contiguous and start at 1")
    if len(names) != len(set(names)):
        raise SchemaMigrationError("CORE schema migration names must be unique")


def _database_error_code(exc: oracledb.DatabaseError) -> int | None:
    if not exc.args:
        return None
    return getattr(exc.args[0], "code", None)


async def _acquire_migration_lock(conn: oracledb.AsyncConnection) -> str:
    """Claim the persistent migration lease without requiring DBMS_LOCK grants."""
    owner = uuid4().hex
    deadline = time.monotonic() + _MIGRATION_LOCK_TIMEOUT_SECONDS
    while True:
        await execute_sql(
            conn,
            "DELETE FROM aio_schema_migration_lock WHERE lock_id = 1 AND expires_at < SYSTIMESTAMP",
            ignored_error_codes=_STRICT_DDL_ERROR_CODES,
        )
        try:
            await execute_sql(
                conn,
                f"""
                INSERT INTO aio_schema_migration_lock (lock_id, owner, expires_at)
                VALUES (1, :owner, SYSTIMESTAMP + INTERVAL '{_MIGRATION_LOCK_LEASE_SECONDS}' SECOND)
                """,
                binds={"owner": owner},
                ignored_error_codes=_STRICT_DDL_ERROR_CODES,
            )
            return owner
        except oracledb.DatabaseError as exc:
            if _database_error_code(exc) != 1:
                raise
        if time.monotonic() >= deadline:
            raise SchemaMigrationError("Timed out waiting for the CORE schema migration lock")
        await asyncio.sleep(_MIGRATION_LOCK_POLL_SECONDS)


async def _refresh_migration_lock(conn: oracledb.AsyncConnection, owner: str) -> None:
    await execute_sql(
        conn,
        _REFRESH_MIGRATION_LOCK,
        binds={"owner": owner},
        ignored_error_codes=_STRICT_DDL_ERROR_CODES,
    )


async def _release_migration_lock(conn: oracledb.AsyncConnection, owner: str) -> None:
    await execute_sql(
        conn,
        "DELETE FROM aio_schema_migration_lock WHERE lock_id = 1 AND owner = :owner",
        binds={"owner": owner},
        ignored_error_codes=_STRICT_DDL_ERROR_CODES,
    )


async def run_schema_migrations(
    conn: oracledb.AsyncConnection,
    migrations: tuple[SchemaMigration, ...] = MIGRATIONS,
) -> None:
    """Apply pending migrations once and reject changed or unknown history."""
    _validate_registry(migrations)
    await execute_sql(conn, MIGRATION_TABLE_DDL, ignored_error_codes=_STRICT_DDL_ERROR_CODES)
    await execute_sql(conn, MIGRATION_LOCK_TABLE_DDL, ignored_error_codes=_STRICT_DDL_ERROR_CODES)
    owner = await _acquire_migration_lock(conn)
    try:
        rows = await execute_sql(
            conn,
            "SELECT version, name, checksum FROM aio_schema_migrations ORDER BY version",
            ignored_error_codes=_STRICT_DDL_ERROR_CODES,
        )
        applied = {int(version): (name, checksum) for version, name, checksum in rows or []}
        known_versions = {migration.version for migration in migrations}
        unknown_versions = sorted(set(applied) - known_versions)
        if unknown_versions:
            raise SchemaMigrationError(
                f"CORE schema contains migrations newer than this application: {unknown_versions}"
            )

        for migration in migrations:
            await _refresh_migration_lock(conn, owner)
            recorded = applied.get(migration.version)
            if recorded is not None:
                if recorded != (migration.name, migration.checksum):
                    raise SchemaMigrationError(
                        f"CORE schema migration {migration.version} does not match its registered checksum"
                    )
                await _verify_postconditions(conn, migration)
                continue

            for statement in migration.statements:
                await execute_sql(conn, statement, ignored_error_codes=_STRICT_DDL_ERROR_CODES)
                await _refresh_migration_lock(conn, owner)
            await _verify_postconditions(conn, migration)
            await execute_sql(
                conn,
                """
                INSERT INTO aio_schema_migrations (version, name, checksum)
                VALUES (:version, :name, :checksum)
                """,
                binds={"version": migration.version, "name": migration.name, "checksum": migration.checksum},
                ignored_error_codes=_STRICT_DDL_ERROR_CODES,
            )
    finally:
        await _release_migration_lock(conn, owner)
