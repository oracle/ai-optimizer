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

    with pytest.raises(ValueError, match="Authentication authority does not match"):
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


async def test_oidc_authority_refuses_wrong_admin_subject(monkeypatch):
    app_settings = _settings(
        oidc_issuer="https://identity.example.test",
        oidc_admin_subject="configured-admin",
    )
    now = datetime.now(UTC)
    authority = (*repository._configured_authority(app_settings, ("LOGICAL_DB", "APP_SCHEMA")), now, now)
    execute = AsyncMock(
        side_effect=[
            [authority],
            [(None, "OIDC", app_settings.oidc_issuer, "different-admin")],
        ]
    )
    monkeypatch.setattr(repository, "authority_identity", AsyncMock(return_value=("LOGICAL_DB", "APP_SCHEMA")))
    monkeypatch.setattr(repository, "require_core_pool", lambda: _pool_for(object()))
    monkeypatch.setattr(repository, "execute_sql", execute)

    with pytest.raises(ValueError, match="Reserved Admin identity"):
        await repository.verify_authority(app_settings)


async def test_bind_authority_migrates_pristine_oidc_admin_to_database(monkeypatch):
    oidc_settings = _settings(
        oidc_issuer="https://identity.example.test",
        oidc_admin_subject="oidc-admin",
    )
    local_settings = _settings()
    identity = ("LOGICAL_DB", "APP_SCHEMA")
    now = datetime.now(UTC)
    existing = (*repository._configured_authority(oidc_settings, identity), now, now)
    admin = (
        repository.ADMIN_USER_ID.bytes,
        "OIDC",
        None,
        oidc_settings.oidc_issuer,
        oidc_settings.oidc_admin_subject,
        "ADMIN",
        "ACTIVE",
    )
    execute = AsyncMock(
        side_effect=[
            [existing],
            None,
            None,
            None,
            [admin],
            [(0, 0)],
            None,
            None,
            None,
        ]
    )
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
    assert sum(statement.startswith("LOCK TABLE") for statement in statements) == 3
    authority_update = next(call for call in execute.await_args_list if "UPDATE aio_auth_authority SET" in call.args[1])
    assert authority_update.args[2]["auth_mode"] == "LOCAL_USERS"
    admin_update = next(call for call in execute.await_args_list if "UPDATE aio_users SET" in call.args[1])
    assert admin_update.args[2]["database_username"] == "APP_ADMIN"


@pytest.mark.parametrize(
    ("users", "activity"),
    [
        (
            [
                (repository.ADMIN_USER_ID.bytes, "OIDC", None, "issuer", "subject", "ADMIN", "ACTIVE"),
                (b"x" * 16, "OIDC", None, "issuer", "member", "MEMBER", "ACTIVE"),
            ],
            [(0, 0)],
        ),
        ([(repository.ADMIN_USER_ID.bytes, "OIDC", None, "issuer", "subject", "ADMIN", "ACTIVE")], [(1, 0)]),
        ([(repository.ADMIN_USER_ID.bytes, "OIDC", None, "issuer", "subject", "ADMIN", "ACTIVE")], [(0, 1)]),
    ],
    ids=["member", "session", "audit"],
)
async def test_pristine_authority_migration_refuses_authentication_history(monkeypatch, users, activity):
    app_settings = _settings()
    existing = ("OIDC", repository.SCHEMA_VERSION, "LOGICAL_DB", "APP_SCHEMA", "issuer", "subject")
    expected = repository._configured_authority(app_settings, ("LOGICAL_DB", "APP_SCHEMA"))
    side_effect = [None, None, None, users]
    if len(users) == 1:
        side_effect.append(activity)
    execute = AsyncMock(side_effect=side_effect)
    monkeypatch.setattr(repository, "execute_sql", execute)

    migrated = await repository._migrate_pristine_authority(cast(Any, object()), existing, expected, app_settings)

    assert migrated is False
    assert not any("UPDATE aio_auth" in call.args[1] for call in execute.await_args_list)


async def test_pristine_authority_migration_refuses_different_core(monkeypatch):
    app_settings = _settings()
    existing = ("OIDC", repository.SCHEMA_VERSION, "OTHER_DB", "APP_SCHEMA", "issuer", "subject")
    expected = repository._configured_authority(app_settings, ("LOGICAL_DB", "APP_SCHEMA"))
    execute = AsyncMock()
    monkeypatch.setattr(repository, "execute_sql", execute)

    migrated = await repository._migrate_pristine_authority(cast(Any, object()), existing, expected, app_settings)

    assert migrated is False
    execute.assert_not_awaited()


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
    execute = AsyncMock(side_effect=[[("OIDC", "old-subject")], None, None, None, None])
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


async def test_oidc_admin_recovery_rejects_database_authentication(monkeypatch):
    conn = SimpleNamespace(commit=AsyncMock())
    monkeypatch.setattr(repository, "require_core_pool", lambda: _pool_for(conn))
    monkeypatch.setattr(repository, "execute_sql", AsyncMock(return_value=[("LOCAL_USERS", None)]))

    with pytest.raises(ValueError, match="requires OIDC mode"):
        await repository.recover_oidc_admin_subject("new-subject")

    conn.commit.assert_not_awaited()
