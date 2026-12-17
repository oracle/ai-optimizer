"""
Copyright (c) 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.

Tests for ordered CORE schema migrations.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import oracledb
import pytest

from server.app.database.migrations import (
    MIGRATIONS,
    SchemaMigration,
    SchemaMigrationError,
    run_schema_migrations,
)
from server.app.database.objects import SCHEMA_DDL
from server.app.database.sql import execute_sql
from tests.oracle import TEST_DB_CONFIG

_BASELINE_COUNT_QUERIES = {
    "settings": "SELECT COUNT(*) FROM aio_settings",
    "testsets": "SELECT COUNT(*) FROM aio_testsets",
    "testset_qa": "SELECT COUNT(*) FROM aio_testset_qa",
    "evaluations": "SELECT COUNT(*) FROM aio_evaluations",
    "embed_jobs": "SELECT COUNT(*) FROM aio_embed_jobs",
    "auth_authority": "SELECT COUNT(*) FROM aio_auth_authority",
    "users": "SELECT COUNT(*) FROM aio_users",
    "auth_sessions": "SELECT COUNT(*) FROM aio_auth_sessions",
    "auth_audit": "SELECT COUNT(*) FROM aio_auth_audit",
    "memory_stores": "SELECT COUNT(*) FROM aio_memory_stores",
    "memory_active_threads": "SELECT COUNT(*) FROM aio_memory_active_threads",
    "memory_pending_turns": "SELECT COUNT(*) FROM aio_memory_pending_turns",
}


async def _baseline_counts(conn) -> dict[str, int]:
    counts = {}
    for name, query in _BASELINE_COUNT_QUERIES.items():
        rows = await execute_sql(conn, query, ignored_error_codes=frozenset())
        assert rows is not None
        counts[name] = int(rows[0][0])
    return counts


def _catalog_rows(sql: str) -> list[tuple[str]]:
    names = frozenset().union(*(migration.required_tables for migration in MIGRATIONS))
    if "FROM user_indexes" in sql:
        names = frozenset().union(*(migration.required_indexes for migration in MIGRATIONS))
    return [(name,) for name in sorted(names)]


@pytest.mark.unit
def test_migration_checksum_is_stable_and_covers_statements():
    migration = SchemaMigration(version=1, name="example", statements=("SELECT 1 FROM dual",))
    same = SchemaMigration(version=1, name="example", statements=("SELECT 1 FROM dual",))
    changed = SchemaMigration(version=1, name="example", statements=("SELECT 2 FROM dual",))

    assert migration.checksum == same.checksum
    assert migration.checksum != changed.checksum


@pytest.mark.unit
async def test_run_schema_migrations_applies_only_pending_migrations():
    conn = MagicMock()
    executed: list[tuple[str, dict | None]] = []

    async def _execute(_conn, sql, binds=None, **_kwargs):
        executed.append((sql, binds))
        if "SELECT version, name, checksum" in sql:
            baseline = MIGRATIONS[0]
            return [(baseline.version, baseline.name, baseline.checksum)]
        if "FROM user_tables" in sql or "FROM user_indexes" in sql:
            return _catalog_rows(sql)
        return None

    with patch("server.app.database.migrations.execute_sql", new_callable=AsyncMock, side_effect=_execute):
        await run_schema_migrations(conn)

    inserts = [(sql, binds) for sql, binds in executed if "INSERT INTO aio_schema_migrations" in sql]
    assert len(inserts) == len(MIGRATIONS) - 1
    assert [binds for _sql, binds in inserts] == [
        {"version": migration.version, "name": migration.name, "checksum": migration.checksum}
        for migration in MIGRATIONS[1:]
    ]
    assert all(
        statement in [sql for sql, _binds in executed]
        for migration in MIGRATIONS[1:]
        for statement in migration.statements
    )


@pytest.mark.unit
async def test_run_schema_migrations_rejects_checksum_mismatch_and_releases_lock():
    conn = MagicMock()
    executed: list[str] = []

    async def _execute(_conn, sql, **_kwargs):
        executed.append(sql)
        if "SELECT version, name, checksum" in sql:
            return [(1, MIGRATIONS[0].name, "changed")]
        return None

    with (
        patch("server.app.database.migrations.execute_sql", new_callable=AsyncMock, side_effect=_execute),
        pytest.raises(SchemaMigrationError, match="registered checksum"),
    ):
        await run_schema_migrations(conn)

    assert "DELETE FROM aio_schema_migration_lock" in executed[-1]


@pytest.mark.unit
async def test_run_schema_migrations_rejects_newer_database_history():
    conn = MagicMock()

    async def _execute(_conn, sql, **_kwargs):
        if "SELECT version, name, checksum" in sql:
            return [(99, "future", "digest")]
        return None

    with (
        patch("server.app.database.migrations.execute_sql", new_callable=AsyncMock, side_effect=_execute),
        pytest.raises(SchemaMigrationError, match="newer than this application"),
    ):
        await run_schema_migrations(conn)


@pytest.mark.unit
async def test_run_schema_migrations_records_only_after_postconditions_pass():
    conn = MagicMock()
    executed: list[str] = []

    async def _execute(_conn, sql, **_kwargs):
        executed.append(sql)
        if "SELECT version, name, checksum" in sql:
            return []
        if "FROM user_tables" in sql or "FROM user_indexes" in sql:
            return []
        return None

    with (
        patch("server.app.database.migrations.execute_sql", new_callable=AsyncMock, side_effect=_execute),
        pytest.raises(SchemaMigrationError, match="is incomplete"),
    ):
        await run_schema_migrations(conn)

    assert not any("INSERT INTO aio_schema_migrations" in sql for sql in executed)


@pytest.mark.unit
async def test_run_schema_migrations_requires_contiguous_registry():
    conn = MagicMock()
    invalid = (SchemaMigration(version=2, name="not_a_baseline"),)

    with (
        patch("server.app.database.migrations.execute_sql", new_callable=AsyncMock) as execute,
        pytest.raises(SchemaMigrationError, match="contiguous"),
    ):
        await run_schema_migrations(conn, invalid)

    execute.assert_not_awaited()


@pytest.mark.integration
@pytest.mark.db
async def test_run_schema_migrations_real(async_oracle_connection):
    """Apply and recheck migrations without changing existing CORE data."""
    conn = async_oracle_connection
    conn.autocommit = True
    for statement in SCHEMA_DDL:
        await execute_sql(conn, statement, ignored_error_codes=frozenset())

    await run_schema_migrations(conn)
    await execute_sql(
        conn,
        "DELETE FROM aio_settings WHERE client = :client",
        binds={"client": "MIGRATION_TEST"},
        ignored_error_codes=frozenset(),
    )
    await execute_sql(
        conn,
        "INSERT INTO aio_settings (client, settings) VALUES (:client, :settings)",
        binds={"client": "MIGRATION_TEST", "settings": {"preserved": True}},
        input_sizes={"settings": oracledb.DB_TYPE_JSON},
        ignored_error_codes=frozenset(),
    )
    user, session, testset, evaluation = (uuid4().bytes for _ in range(4))
    await execute_sql(
        conn,
        "INSERT INTO aio_users (user_id,username,auth_source,database_username,role,status) "
        "VALUES (:id,'MIGRATION_USER','DATABASE_END_USER','MIGRATION_USER','MEMBER','ACTIVE')",
        {"id": user},
    )
    await execute_sql(
        conn,
        "INSERT INTO aio_auth_sessions (session_id,user_id,token_digest,expires) "
        "VALUES (:id,:user_id,:digest,SYSTIMESTAMP + INTERVAL '1' DAY)",
        {"id": session, "user_id": user, "digest": bytes(32)},
    )
    await execute_sql(
        conn,
        "INSERT INTO aio_memory_stores (memory_store_id,alias,search_strategy,created_by) "
        "VALUES ('MIGRATION_TEST','MIGRATION_TEST','KEYWORD',:user_id)",
        {"user_id": user},
    )
    await execute_sql(conn, "INSERT INTO aio_testsets (tid,name) VALUES (:id,'MIGRATION_TEST')", {"id": testset})
    await execute_sql(
        conn,
        "INSERT INTO aio_evaluations (eid,tid,correctness) VALUES (:id,:tid,1)",
        {"id": evaluation, "tid": testset},
    )
    await execute_sql(
        conn,
        "INSERT INTO aio_embed_jobs (job_id,client,owner_pod,status,target_db) "
        "VALUES ('MIGRATION_TEST','MIGRATION_TEST','test','SUCCEEDED','CORE')",
    )
    baseline_counts = await _baseline_counts(conn)
    await execute_sql(conn, "DELETE FROM aio_schema_migrations", ignored_error_codes=frozenset())
    await execute_sql(conn, "DROP TABLE aio_automation_requests PURGE", ignored_error_codes=frozenset())
    await run_schema_migrations(conn)

    rows = await execute_sql(
        conn,
        "SELECT version, name, checksum FROM aio_schema_migrations ORDER BY version",
        ignored_error_codes=frozenset(),
    )
    assert rows == [(migration.version, migration.name, migration.checksum) for migration in MIGRATIONS]
    settings_rows = await execute_sql(
        conn,
        "SELECT settings FROM aio_settings WHERE client = :client",
        binds={"client": "MIGRATION_TEST"},
        ignored_error_codes=frozenset(),
    )
    assert settings_rows == [({"preserved": True},)]
    assert await execute_sql(conn, "SELECT role FROM aio_users WHERE user_id=:id", {"id": user}) == [("MEMBER",)]
    assert await execute_sql(conn, "SELECT user_id FROM aio_auth_sessions WHERE session_id=:id", {"id": session})
    assert await execute_sql(
        conn, "SELECT search_strategy FROM aio_memory_stores WHERE memory_store_id='MIGRATION_TEST'"
    ) == [("KEYWORD",)]
    assert await execute_sql(conn, "SELECT correctness FROM aio_evaluations WHERE eid=:id", {"id": evaluation}) == [
        (1,)
    ]
    assert await execute_sql(conn, "SELECT status FROM aio_embed_jobs WHERE job_id='MIGRATION_TEST'") == [
        ("SUCCEEDED",)
    ]
    assert await _baseline_counts(conn) == baseline_counts
    await execute_sql(conn, "DELETE FROM aio_memory_stores WHERE memory_store_id='MIGRATION_TEST'")
    await execute_sql(conn, "DELETE FROM aio_users WHERE user_id=:id", {"id": user})
    await execute_sql(conn, "DELETE FROM aio_testsets WHERE tid=:id", {"id": testset})
    await execute_sql(conn, "DELETE FROM aio_embed_jobs WHERE job_id='MIGRATION_TEST'")
    await execute_sql(
        conn,
        "DELETE FROM aio_settings WHERE client = :client",
        binds={"client": "MIGRATION_TEST"},
        ignored_error_codes=frozenset(),
    )


@pytest.mark.integration
@pytest.mark.db
async def test_run_schema_migrations_serializes_concurrent_startup(async_oracle_connection):
    """Concurrent startup records each migration exactly once."""
    bootstrap_conn = async_oracle_connection
    bootstrap_conn.autocommit = True
    for statement in SCHEMA_DDL:
        await execute_sql(bootstrap_conn, statement, ignored_error_codes=frozenset())
    await run_schema_migrations(bootstrap_conn)
    await execute_sql(
        bootstrap_conn,
        "DELETE FROM aio_schema_migrations",
        ignored_error_codes=frozenset(),
    )

    connections = [
        await oracledb.connect_async(
            user=TEST_DB_CONFIG["db_username"],
            password=TEST_DB_CONFIG["db_password"],
            dsn=TEST_DB_CONFIG["db_dsn"],
        )
        for _ in range(2)
    ]
    try:
        for conn in connections:
            conn.autocommit = True
        await asyncio.gather(*(run_schema_migrations(conn) for conn in connections))
    finally:
        for conn in connections:
            await conn.close()

    rows = await execute_sql(
        bootstrap_conn,
        """
        SELECT version, COUNT(*)
          FROM aio_schema_migrations
         GROUP BY version
         ORDER BY version
        """,
        ignored_error_codes=frozenset(),
    )
    assert rows == [(migration.version, 1) for migration in MIGRATIONS]
