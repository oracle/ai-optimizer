"""Tests for OCI IAM Agent Memory token and request identity handling."""

import asyncio
from types import SimpleNamespace
from typing import Literal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from server.app.agent_memory import security
from server.app.agent_memory.security import MemorySecurityConfig, MemorySecurityContextResolver, memory_end_user_name
from server.app.auth.models import AuthContext, Principal, RequestCredential
from server.app.core.settings import Settings


def _config() -> MemorySecurityConfig:
    return MemorySecurityConfig(
        token_endpoint="https://domain.example.test/oauth2/v1/token",
        client_id="server-client",
        client_secret=SecretStr("server-secret"),
        scope="db-scope",
        runtime_username="AIO_MEMORY_RUNTIME",
        runtime_password=SecretStr("runtime-password"),
    )


def _context(
    *, auth_source: Literal["oidc", "database_end_user"] = "oidc", token: str = "verified-user-token"
) -> AuthContext:
    uid = uuid4()
    return AuthContext(
        principal=Principal(
            user_id=uid,
            subject=f"subject-{uid}",
            username="member",
            auth_source=auth_source,
            roles=frozenset({"member"}),
        ),
        credential=RequestCredential(kind="bearer", value=token),
        workspace_key=f"user:{uid}",
    )


def test_local_configuration_needs_no_memory_settings():
    assert MemorySecurityConfig.from_settings(Settings.model_construct()) is None


def test_partial_protected_configuration_fails():
    settings = Settings.model_construct(memory_oci_client_id="server-client")
    with pytest.raises(ValueError, match="complete OCI IAM"):
        MemorySecurityConfig.from_settings(settings)


async def test_database_token_is_reused_and_refreshed_per_request(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(security, "monotonic", lambda: clock[0])
    result = MagicMock(spec=httpx.Response)
    result.json.side_effect = [
        {"access_token": "database-token-1", "expires_in": 300},
        {"access_token": "database-token-2", "expires_in": 300},
    ]
    post = AsyncMock(return_value=result)
    client = AsyncMock()
    client.__aenter__.return_value = SimpleNamespace(post=post)
    monkeypatch.setattr(security.httpx, "AsyncClient", lambda **_: client)
    create_context = MagicMock(
        side_effect=lambda database_token, end_user_identity: (database_token, end_user_identity)
    )
    monkeypatch.setattr(security.oracledb, "create_end_user_security_context", create_context)
    resolver = MemorySecurityContextResolver(_config())
    job_user = uuid4()
    job_context = await resolver.for_user(job_user)
    assert job_context == ("database-token-1", (memory_end_user_name(job_user), None))

    assert await resolver(_context(auth_source="database_end_user")) is None
    assert post.await_count == 1
    first, second = _context(token="first"), _context(token="second")
    assert await asyncio.gather(resolver(first), resolver(second)) == [
        ("database-token-1", (memory_end_user_name(first.principal.user_id), None)),
        ("database-token-1", (memory_end_user_name(second.principal.user_id), None)),
    ]
    assert post.await_count == 1
    clock[0] = 241
    assert await resolver(first) == ("database-token-2", (memory_end_user_name(first.principal.user_id), None))
    assert post.await_count == 2
    assert post.await_args is not None
    assert post.await_args.kwargs["data"] == {"grant_type": "client_credentials", "scope": "db-scope"}
