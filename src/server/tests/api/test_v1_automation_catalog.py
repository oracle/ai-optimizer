"""Tests for the aggregate automation catalog endpoint."""

from unittest.mock import AsyncMock

import pytest

from server.app.automation.schemas import CatalogEntry


@pytest.mark.unit
@pytest.mark.anyio
async def test_catalog_requires_authentication(app_client):
    response = await app_client.get("/v1/automation/catalog")
    assert response.status_code == 401


@pytest.mark.unit
@pytest.mark.anyio
async def test_catalog_aggregates_safe_internal_catalogs(app_client, auth_headers, monkeypatch):
    monkeypatch.setattr(
        "server.app.api.v1.endpoints.automation._safe_model_entries",
        lambda: (CatalogEntry(key="openai/model", name="model", available=True),),
    )
    monkeypatch.setattr(
        "server.app.api.v1.endpoints.automation._safe_tool_entries",
        AsyncMock(return_value=(CatalogEntry(key="tool", name="tool", available=True),)),
    )
    monkeypatch.setattr("server.app.api.v1.endpoints.automation._safe_vector_entries", lambda: ())
    monkeypatch.setattr("server.app.api.v1.endpoints.automation._safe_memory_entries", lambda: ())
    monkeypatch.setattr(
        "server.app.api.v1.endpoints.automation.repository.list_definitions",
        AsyncMock(return_value=[]),
    )

    response = await app_client.get("/v1/automation/catalog", headers=auth_headers)

    assert response.status_code == 200
    assert response.json() == {
        "models": [
            {
                "key": "openai/model",
                "name": "model",
                "available": True,
                "reason": None,
                "metadata": {},
            }
        ],
        "tools": [{"key": "tool", "name": "tool", "available": True, "reason": None, "metadata": {}}],
        "vector_stores": [],
        "memory_stores": [],
        "execution_profiles": [],
    }
