"""Authorization and response tests for automation definition endpoints."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from server.app.auth.models import Principal
from server.app.auth.service import AUTHENTICATORS
from server.app.automation.repository import DefinitionConflictError
from server.app.automation.schemas import AgentDefinition, DefinitionDetail, DefinitionRevision, DefinitionSummary

_ADMIN_ID = UUID("f4304c28-4bf6-5e7d-a284-33cc0a5a6c01")
_MEMBER_ID = UUID("0fc6d82d-56ea-44c6-933f-a50fe69db9e0")


def _summary(*, enabled: bool = True, archived: bool = False) -> DefinitionSummary:
    now = datetime.now(timezone.utc)
    return DefinitionSummary(
        definition_id="aio_agent_" + "a" * 32,
        kind="agent",
        name="Researcher",
        description=None,
        current_revision=1,
        enabled=enabled,
        archived=archived,
        created_by=_ADMIN_ID,
        updated_by=_ADMIN_ID,
        created=now,
        updated=now,
    )


def _detail() -> DefinitionDetail:
    summary = _summary()
    return DefinitionDetail(
        **summary.model_dump(),
        revision=DefinitionRevision(
            definition_id=summary.definition_id,
            revision=1,
            schema_version=1,
            spec=AgentDefinition(kind="agent", role="Researcher", instructions="Use evidence."),
            content_hash="f" * 64,
            created=summary.created,
        ),
    )


@pytest.fixture
def automation_users(monkeypatch):
    principals = {
        "test-token": Principal(
            user_id=_ADMIN_ID,
            subject="ADMIN",
            username="Admin",
            auth_source="database_end_user",
            roles=frozenset({"admin"}),
        ),
        "member-token": Principal(
            user_id=_MEMBER_ID,
            subject="MEMBER",
            username="Member",
            auth_source="database_end_user",
            roles=frozenset({"member"}),
        ),
    }

    class Authenticator:
        async def authenticate(self, credential):
            return principals[credential.value]

    monkeypatch.setitem(AUTHENTICATORS, "local_users", Authenticator())


@pytest.mark.unit
@pytest.mark.anyio
async def test_definitions_require_authentication(app_client):
    response = await app_client.get("/v1/automation/definitions")
    assert response.status_code == 401


@pytest.mark.unit
@pytest.mark.anyio
async def test_member_list_is_forced_to_enabled_non_archived(app_client, automation_users, monkeypatch):
    list_definitions = AsyncMock(return_value=[_summary()])
    monkeypatch.setattr("server.app.api.v1.endpoints.automation.repository.list_definitions", list_definitions)

    response = await app_client.get(
        "/v1/automation/definitions?enabled=false&archived=true",
        headers={"Authorization": "Bearer member-token"},
    )

    assert response.status_code == 200
    list_definitions.assert_awaited_once_with(
        kind=None,
        include_archived=False,
        enabled=True,
        search=None,
        limit=100,
        offset=0,
    )


@pytest.mark.unit
@pytest.mark.anyio
async def test_member_cannot_create_shared_definition(app_client, automation_users, monkeypatch):
    create_definition = AsyncMock()
    monkeypatch.setattr("server.app.api.v1.endpoints.automation.repository.create_definition", create_definition)

    response = await app_client.post(
        "/v1/automation/definitions",
        headers={"Authorization": "Bearer member-token"},
        json={
            "name": "Researcher",
            "spec": {"kind": "agent", "role": "Researcher", "instructions": "Use evidence."},
        },
    )

    assert response.status_code == 403
    create_definition.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.anyio
async def test_admin_create_uses_verified_actor(app_client, automation_users, monkeypatch):
    detail = _detail()
    create_definition = AsyncMock(return_value=detail)
    monkeypatch.setattr("server.app.api.v1.endpoints.automation.repository.create_definition", create_definition)

    response = await app_client.post(
        "/v1/automation/definitions",
        headers={"Authorization": "Bearer test-token"},
        json={
            "name": "Researcher",
            "spec": {"kind": "agent", "role": "Researcher", "instructions": "Use evidence."},
        },
    )

    assert response.status_code == 201
    call = create_definition.await_args
    assert call is not None
    body = call.args[0]
    assert body.name == "Researcher"
    assert call.args[1] == _ADMIN_ID


@pytest.mark.unit
@pytest.mark.anyio
async def test_repository_conflict_is_http_409(app_client, automation_users, monkeypatch):
    monkeypatch.setattr(
        "server.app.api.v1.endpoints.automation.repository.create_definition",
        AsyncMock(side_effect=DefinitionConflictError("duplicate")),
    )

    response = await app_client.post(
        "/v1/automation/definitions",
        headers={"Authorization": "Bearer test-token"},
        json={
            "name": "Researcher",
            "spec": {"kind": "agent", "role": "Researcher", "instructions": "Use evidence."},
        },
    )

    assert response.status_code == 409
    assert response.json() == {"detail": "duplicate"}


@pytest.mark.unit
@pytest.mark.anyio
async def test_validate_returns_structured_issues(app_client, automation_users):
    response = await app_client.post(
        "/v1/automation/definitions/draft/validate",
        headers={"Authorization": "Bearer test-token"},
        json={"spec": {"kind": "agent", "role": "Researcher"}},
    )

    assert response.status_code == 200
    assert response.json()["valid"] is False
    assert response.json()["issues"][0]["field"]
