"""Oracle authentication repository contract tests."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from server.app.auth import repository
from server.app.core.settings import Settings

pytestmark = pytest.mark.unit


def _settings(**overrides) -> Settings:
    values = {
        "db_username": "APP_ADMIN",
    }
    values.update(overrides)
    return Settings.model_validate(values)


def _pool_for(conn):
    @asynccontextmanager
    async def acquire():
        yield conn

    return SimpleNamespace(acquire=acquire)


async def test_authority_refuses_binding_to_different_core(monkeypatch):
    app_settings = _settings()
    expected = repository._configured_authority(app_settings, ("REPLACEMENT_DB", "APP_SCHEMA"))
    existing = (
        expected[0],
        expected[1],
        "ORIGINAL_DB",
        *expected[3:],
        datetime.now(UTC),
        datetime.now(UTC),
    )
    monkeypatch.setattr(repository, "authority_identity", AsyncMock(return_value=("REPLACEMENT_DB", "APP_SCHEMA")))
    monkeypatch.setattr(repository, "require_core_pool", lambda: _pool_for(object()))
    monkeypatch.setattr(repository, "execute_sql", AsyncMock(return_value=[existing]))

    with pytest.raises(repository.AuthAuthorityNotInitialized, match="Authentication authority does not match"):
        await repository.verify_authority(app_settings)


async def test_authority_accepts_transport_repair_to_same_logical_core(monkeypatch):
    app_settings = _settings()
    now = datetime.now(UTC)
    authority = (*repository._configured_authority(app_settings, ("LOGICAL_DB", "APP_SCHEMA")), now, now)
    execute = AsyncMock(
        side_effect=[
            [authority],
            [(app_settings.db_username, "DATABASE_END_USER", None, None)],
            [("PACKAGE",), ("PACKAGE BODY",)],
            None,
        ]
    )
    conn = SimpleNamespace(commit=AsyncMock())
    monkeypatch.setattr(repository, "authority_identity", AsyncMock(return_value=("LOGICAL_DB", "APP_SCHEMA")))
    monkeypatch.setattr(repository, "require_core_pool", lambda: _pool_for(conn))
    monkeypatch.setattr(repository, "execute_sql", execute)
    monkeypatch.setattr(repository, "_cleanup_expired_sessions", AsyncMock(return_value=0))

    result = await repository.verify_authority(app_settings)

    assert result.database_identity == "LOGICAL_DB"
    assert result.application_schema == "APP_SCHEMA"
    conn.commit.assert_awaited_once()


async def test_authority_identity_includes_database_container(monkeypatch):
    monkeypatch.setattr(repository, "require_core_pool", lambda: _pool_for(object()))
    monkeypatch.setattr(
        repository,
        "execute_sql",
        AsyncMock(side_effect=[[("APPDB", "APP_PDB")], [("APP_SCHEMA",)]]),
    )

    identity = await repository.authority_identity()

    assert identity == ("APPDB:APP_PDB", "APP_SCHEMA")


async def test_oidc_authority_accepts_promoted_admin(monkeypatch):
    app_settings = _settings(
        oidc_issuer="https://identity.example.test",
        oidc_admin_subject="configured-admin",
    )
    now = datetime.now(UTC)
    authority = (*repository._configured_authority(app_settings, ("LOGICAL_DB", "APP_SCHEMA")), now, now)
    execute = AsyncMock(
        side_effect=[
            [authority],
            [(1,)],
            None,
        ]
    )
    conn = SimpleNamespace(commit=AsyncMock())
    monkeypatch.setattr(repository, "authority_identity", AsyncMock(return_value=("LOGICAL_DB", "APP_SCHEMA")))
    monkeypatch.setattr(repository, "require_core_pool", lambda: _pool_for(conn))
    monkeypatch.setattr(repository, "execute_sql", execute)
    monkeypatch.setattr(repository, "_cleanup_expired_sessions", AsyncMock(return_value=0))

    result = await repository.verify_authority(app_settings)

    assert result.oidc_admin_subject == "configured-admin"


async def test_oidc_authority_requires_active_admin(monkeypatch):
    app_settings = _settings(
        oidc_issuer="https://identity.example.test",
        oidc_admin_subject="configured-admin",
    )
    now = datetime.now(UTC)
    authority = (*repository._configured_authority(app_settings, ("LOGICAL_DB", "APP_SCHEMA")), now, now)
    monkeypatch.setattr(repository, "authority_identity", AsyncMock(return_value=("LOGICAL_DB", "APP_SCHEMA")))
    monkeypatch.setattr(repository, "require_core_pool", lambda: _pool_for(object()))
    monkeypatch.setattr(repository, "execute_sql", AsyncMock(side_effect=[[authority], [(0,)]]))

    with pytest.raises(repository.AuthAuthorityNotInitialized, match="no active Admin"):
        await repository.verify_authority(app_settings)


async def test_bind_authority_resets_oidc_realm_to_database_authentication(monkeypatch):
    oidc_settings = _settings(
        oidc_issuer="https://identity.example.test",
        oidc_admin_subject="oidc-admin",
    )
    local_settings = _settings()
    identity = ("LOGICAL_DB", "APP_SCHEMA")
    now = datetime.now(UTC)
    existing = (*repository._configured_authority(oidc_settings, identity), now, now)
    execute = AsyncMock(side_effect=[[existing], *([None] * 39)])
    conn = SimpleNamespace(autocommit=True, commit=AsyncMock(), rollback=AsyncMock())
    expected = SimpleNamespace(auth_mode="local_users")
    monkeypatch.setattr(repository, "authority_identity", AsyncMock(return_value=identity))
    monkeypatch.setattr(repository, "require_core_pool", lambda: _pool_for(conn))
    monkeypatch.setattr(repository, "execute_sql", execute)
    monkeypatch.setattr(repository, "verify_authority", AsyncMock(return_value=expected))

    result = await repository.bind_authority(local_settings)

    assert result is expected
    assert conn.autocommit is True
    conn.commit.assert_awaited_once()
    conn.rollback.assert_not_awaited()
    statements = [call.args[1] for call in execute.await_args_list]
    assert statements[0].endswith("FOR UPDATE")
    assert "SELECT 1 FROM aio_memory_active_threads" in statements[1]
    assert "aio_memory_pending_turns" in statements[1]
    assert sum(statement.startswith("LOCK TABLE") for statement in statements) == 18
    assert "DELETE FROM aio_automation_requests" in statements
    assert "DELETE FROM aio_notifications" in statements
    assert "DELETE FROM aio_schedule_fires" in statements
    assert "DELETE FROM aio_schedules" in statements
    assert "DELETE FROM aio_job_evaluations" in statements
    assert "DELETE FROM aio_jobs" in statements
    assert "DELETE FROM aio_worker_heartbeats" in statements
    assert "DELETE FROM aio_auth_sessions" in statements
    assert "DELETE FROM aio_auth_audit" in statements
    assert "DELETE FROM aio_embed_jobs WHERE client LIKE 'user:%'" in statements
    assert "DELETE FROM aio_settings WHERE client LIKE 'user:%'" in statements
    assert "DELETE FROM aio_users" in statements
    authority_update = next(call for call in execute.await_args_list if "UPDATE aio_auth_authority SET" in call.args[1])
    assert authority_update.args[2]["auth_mode"] == "LOCAL_USERS"
    admin_insert = next(call for call in execute.await_args_list if "MERGE INTO aio_users" in call.args[1])
    assert admin_insert.args[2]["database_username"] == "APP_ADMIN"


async def test_realm_reset_refuses_different_core(monkeypatch):
    app_settings = _settings()
    existing = ("OIDC", repository.SCHEMA_VERSION, "OTHER_DB", "APP_SCHEMA", "issuer", "subject")
    expected = repository._configured_authority(app_settings, ("LOGICAL_DB", "APP_SCHEMA"))
    execute = AsyncMock()
    monkeypatch.setattr(repository, "execute_sql", execute)

    with pytest.raises(ValueError, match="Authentication authority does not match"):
        await repository._reset_authentication_realm(cast(Any, object()), existing, expected)
    execute.assert_not_awaited()


async def test_realm_reset_aborts_while_user_memory_exists(monkeypatch):
    app_settings = _settings()
    existing = ("OIDC", repository.SCHEMA_VERSION, "LOGICAL_DB", "APP_SCHEMA", "issuer", "subject")
    expected = repository._configured_authority(app_settings, ("LOGICAL_DB", "APP_SCHEMA"))
    execute = AsyncMock(return_value=[(1,)])
    monkeypatch.setattr(repository, "execute_sql", execute)

    with pytest.raises(ValueError, match="Agent Memory data"):
        await repository._reset_authentication_realm(cast(Any, object()), existing, expected)

    assert len(execute.await_args_list) == 1


async def test_oidc_resolution_locks_and_checks_runtime_authority(monkeypatch):
    app_settings = _settings(
        oidc_issuer="https://identity.example.test",
        oidc_admin_subject="oidc-admin",
    )
    conn = SimpleNamespace(commit=AsyncMock())
    execute = AsyncMock(
        side_effect=[
            [("OIDC", repository.SCHEMA_VERSION, app_settings.oidc_issuer, app_settings.oidc_admin_subject)],
            None,
        ]
    )
    monkeypatch.setattr(repository, "settings", app_settings)
    monkeypatch.setattr(repository, "require_core_pool", lambda: _pool_for(conn))
    monkeypatch.setattr(repository, "execute_sql", execute)
    monkeypatch.setattr(
        repository,
        "get_user_by_oidc_subject",
        AsyncMock(return_value=SimpleNamespace(user_id=repository.ADMIN_USER_ID)),
    )
    assert app_settings.oidc_issuer is not None
    assert app_settings.oidc_admin_subject is not None

    await repository.resolve_oidc_user(
        issuer=app_settings.oidc_issuer,
        subject=app_settings.oidc_admin_subject,
        username="admin",
        display_name=None,
        email=None,
    )

    assert execute.await_args_list[0].args[1].endswith("FOR UPDATE")
    assert "MERGE INTO aio_users" in execute.await_args_list[1].args[1]


async def test_oidc_resolution_accepts_recovered_admin_existing_identity(monkeypatch):
    app_settings = _settings(
        oidc_issuer="https://identity.example.test",
        oidc_admin_subject="recovered-admin",
    )
    recovered_user_id = UUID("5b714e2f-69ea-46b0-834c-dff4d8c3e708")
    recovered_user = SimpleNamespace(user_id=recovered_user_id, role="admin")
    conn = SimpleNamespace(commit=AsyncMock())
    execute = AsyncMock(
        side_effect=[
            [("OIDC", repository.SCHEMA_VERSION, app_settings.oidc_issuer, app_settings.oidc_admin_subject)],
            None,
        ]
    )
    monkeypatch.setattr(repository, "settings", app_settings)
    monkeypatch.setattr(repository, "require_core_pool", lambda: _pool_for(conn))
    monkeypatch.setattr(repository, "execute_sql", execute)
    monkeypatch.setattr(repository, "get_user_by_oidc_subject", AsyncMock(return_value=recovered_user))
    assert app_settings.oidc_issuer is not None
    assert app_settings.oidc_admin_subject is not None

    resolved = await repository.resolve_oidc_user(
        issuer=app_settings.oidc_issuer,
        subject=app_settings.oidc_admin_subject,
        username="recovered-admin",
        display_name=None,
        email=None,
    )

    assert resolved is recovered_user


async def test_oidc_resolution_rejects_stale_replica(monkeypatch):
    app_settings = _settings(
        oidc_issuer="https://identity.example.test",
        oidc_admin_subject="oidc-admin",
    )
    conn = SimpleNamespace(commit=AsyncMock())
    execute = AsyncMock(return_value=[("LOCAL_USERS", repository.SCHEMA_VERSION, None, None)])
    monkeypatch.setattr(repository, "settings", app_settings)
    monkeypatch.setattr(repository, "require_core_pool", lambda: _pool_for(conn))
    monkeypatch.setattr(repository, "execute_sql", execute)
    assert app_settings.oidc_issuer is not None

    with pytest.raises(repository.AuthAuthorityNotInitialized):
        await repository.resolve_oidc_user(
            issuer=app_settings.oidc_issuer,
            subject="member",
            username="member",
            display_name=None,
            email=None,
        )

    assert len(execute.await_args_list) == 1
    conn.commit.assert_not_awaited()


async def test_oidc_admin_can_promote_existing_member(monkeypatch):
    app_settings = _settings(
        oidc_issuer="https://identity.example.test",
        oidc_admin_subject="bootstrap-admin",
    )
    actor_id = UUID("f4304c28-4bf6-5e7d-a284-33cc0a5a6c01")
    user_id = UUID("5b714e2f-69ea-46b0-834c-dff4d8c3e708")
    authority = ("OIDC", repository.SCHEMA_VERSION, app_settings.oidc_issuer, app_settings.oidc_admin_subject)
    execute = AsyncMock(side_effect=[[authority], [("OIDC", "MEMBER", "ACTIVE")], None, None])
    conn = SimpleNamespace(autocommit=True, commit=AsyncMock(), rollback=AsyncMock())
    expected = SimpleNamespace(user_id=user_id, role="admin")
    monkeypatch.setattr(repository, "settings", app_settings)
    monkeypatch.setattr(repository, "require_core_pool", lambda: _pool_for(conn))
    monkeypatch.setattr(repository, "execute_sql", execute)
    monkeypatch.setattr(repository, "get_user_by_id", AsyncMock(return_value=expected))

    result = await repository.set_oidc_user_role(actor_id, user_id, "admin")

    assert result is expected
    assert execute.await_args_list[0].args[1].endswith("FOR UPDATE")
    role_update = next(call for call in execute.await_args_list if "UPDATE aio_users SET role" in call.args[1])
    assert role_update.args[2]["role"] == "ADMIN"
    audit = next(call for call in execute.await_args_list if "INSERT INTO aio_auth_audit" in call.args[1])
    assert audit.args[2]["event_type"] == "ADMIN_GRANTED"
    assert audit.args[2]["actor_user_id"] == actor_id.bytes
    conn.commit.assert_awaited_once()
    conn.rollback.assert_not_awaited()
    assert conn.autocommit is True


async def test_oidc_last_active_admin_cannot_be_revoked(monkeypatch):
    app_settings = _settings(
        oidc_issuer="https://identity.example.test",
        oidc_admin_subject="bootstrap-admin",
    )
    user_id = UUID("f4304c28-4bf6-5e7d-a284-33cc0a5a6c01")
    authority = ("OIDC", repository.SCHEMA_VERSION, app_settings.oidc_issuer, app_settings.oidc_admin_subject)
    execute = AsyncMock(side_effect=[[authority], [("OIDC", "ADMIN", "ACTIVE")], [(1,)]])
    conn = SimpleNamespace(autocommit=True, commit=AsyncMock(), rollback=AsyncMock())
    monkeypatch.setattr(repository, "settings", app_settings)
    monkeypatch.setattr(repository, "require_core_pool", lambda: _pool_for(conn))
    monkeypatch.setattr(repository, "execute_sql", execute)

    with pytest.raises(ValueError, match="last active Admin"):
        await repository.set_oidc_user_role(user_id, user_id, "member")

    assert not any("UPDATE aio_users SET role" in call.args[1] for call in execute.await_args_list)
    conn.rollback.assert_awaited_once()


async def test_user_and_session_lookups_map_oracle_rows(monkeypatch):
    now = datetime.now(UTC)
    user_row = (
        repository.ADMIN_USER_ID.bytes,
        "Admin",
        "DATABASE_END_USER",
        "APP_ADMIN",
        None,
        None,
        "Admin",
        None,
        "ADMIN",
        "ACTIVE",
        now,
        now,
        None,
    )
    session_id = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
    session_row = (
        session_id.bytes,
        repository.ADMIN_USER_ID.bytes,
        b"a" * 32,
        now,
        now + timedelta(hours=1),
        now,
        None,
        "127.0.0.1",
    )
    execute = AsyncMock(side_effect=[[user_row], [session_row]])
    monkeypatch.setattr(repository, "require_core_pool", lambda: _pool_for(object()))
    monkeypatch.setattr(repository, "execute_sql", execute)

    user = await repository.get_user_by_database_username("app_admin")
    session = await repository.get_session_by_digest(b"a" * 32)

    assert user is not None and user.user_id == repository.ADMIN_USER_ID
    assert user.role == "admin" and user.status == "active"
    assert session is not None and session.session_id == session_id
    assert session.token_digest.get_secret_value() == (b"a" * 32).hex()
    assert (b"a" * 32).hex() not in repr(session)


async def test_cleanup_is_bounded_and_committed(monkeypatch):
    cursor = AsyncMock()
    cursor.__aenter__.return_value = cursor
    cursor.__aexit__.return_value = False
    cursor.rowcount = 7
    conn = SimpleNamespace(cursor=lambda: cursor, commit=AsyncMock())
    monkeypatch.setattr(repository, "require_core_pool", lambda: _pool_for(conn))

    count = await repository.cleanup_expired_sessions(batch_size=25)

    assert count == 7
    assert cursor.execute.await_args.args[1] == {"batch_size": 25}
    conn.commit.assert_awaited_once()


async def test_oidc_admin_recovery_preserves_reserved_user_and_revokes_sessions(monkeypatch):
    conn = SimpleNamespace(commit=AsyncMock())
    execute = AsyncMock(
        side_effect=[
            [("OIDC", "old-subject", "https://identity.example.test")],
            [],
            None,
            None,
            None,
            None,
        ]
    )
    monkeypatch.setattr(repository, "require_core_pool", lambda: _pool_for(conn))
    monkeypatch.setattr(repository, "execute_sql", execute)

    await repository.recover_oidc_admin_subject("new-subject")

    statements = [call.args[1] for call in execute.await_args_list]
    assert any("UPDATE aio_users" in statement for statement in statements)
    assert any("UPDATE aio_auth_sessions" in statement for statement in statements)
    assert any("INSERT INTO aio_auth_audit" in statement for statement in statements)
    admin_update = next(call for call in execute.await_args_list if "UPDATE aio_users" in call.args[1])
    assert admin_update.args[2] == {
        "replacement": "new-subject",
        "user_id": repository.ADMIN_USER_ID.bytes,
    }
    conn.commit.assert_awaited_once()


async def test_oidc_admin_recovery_promotes_existing_user(monkeypatch):
    user_id = UUID("5b714e2f-69ea-46b0-834c-dff4d8c3e708")
    conn = SimpleNamespace(commit=AsyncMock())
    execute = AsyncMock(
        side_effect=[
            [("OIDC", "old-subject", "https://identity.example.test")],
            [(user_id.bytes,)],
            None,
            None,
            None,
            None,
        ]
    )
    monkeypatch.setattr(repository, "require_core_pool", lambda: _pool_for(conn))
    monkeypatch.setattr(repository, "execute_sql", execute)

    await repository.recover_oidc_admin_subject("existing-subject")

    admin_update = next(call for call in execute.await_args_list if "SET role = 'ADMIN'" in call.args[1])
    assert admin_update.args[2] == {"user_id": user_id.bytes}
    session_update = next(call for call in execute.await_args_list if "UPDATE aio_auth_sessions" in call.args[1])
    assert session_update.args[2] == {"user_id": user_id.bytes}


async def test_oidc_admin_recovery_rejects_database_authentication(monkeypatch):
    conn = SimpleNamespace(commit=AsyncMock())
    monkeypatch.setattr(repository, "require_core_pool", lambda: _pool_for(conn))
    monkeypatch.setattr(repository, "execute_sql", AsyncMock(return_value=[("LOCAL_USERS", None, None)]))

    with pytest.raises(ValueError, match="requires OIDC mode"):
        await repository.recover_oidc_admin_subject("new-subject")

    conn.commit.assert_not_awaited()
