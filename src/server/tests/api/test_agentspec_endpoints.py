"""
Copyright (c) 2024, 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.

Tests for the /api/v1/agentspec/ endpoints.
"""
# spell-checker: disable

import pytest


class TestListSpecs:
    """GET /api/v1/agentspec/specs"""

    @pytest.mark.anyio
    async def test_returns_list_of_specs(self, app_client, auth_headers):
        """Endpoint returns each expected, serializable spec with its metadata."""
        response = await app_client.get("/v1/agentspec/specs", headers=auth_headers)
        assert response.status_code == 200
        body = response.json()
        assert isinstance(body, list)
        assert {entry["name"] for entry in body} == {"llm_only", "nl2sql_agent", "vecsearch_flow"}
        for entry in body:
            assert "name" in entry
            assert "description" in entry
            assert "spec" in entry
            assert "error" not in entry["spec"], f"spec {entry['name']!r} failed to serialize"

    @pytest.mark.anyio
    async def test_unauthenticated_rejected(self, app_client):
        """Request without auth headers is rejected."""
        response = await app_client.get("/v1/agentspec/specs")
        assert response.status_code in (401, 403)


class TestGetSpecByName:
    """GET /api/v1/agentspec/specs/{name}"""

    @pytest.mark.anyio
    async def test_known_spec_returns_200(self, app_client, auth_headers):
        """Valid spec name returns 200 with matching name."""
        response = await app_client.get("/v1/agentspec/specs/llm_only", headers=auth_headers)
        assert response.status_code == 200
        body = response.json()
        assert body["name"] == "llm_only"
        assert "spec" in body
        assert isinstance(body["spec"], dict)

    @pytest.mark.anyio
    async def test_unknown_spec_returns_404(self, app_client, auth_headers):
        """Requesting a nonexistent spec name returns 404."""
        response = await app_client.get(
            "/v1/agentspec/specs/this-does-not-exist",
            headers=auth_headers,
        )
        assert response.status_code == 404

    @pytest.mark.anyio
    @pytest.mark.parametrize("name", ["llm_only", "nl2sql_agent", "vecsearch_flow"])
    async def test_each_individual_spec_serializes_without_error(self, app_client, auth_headers, name):
        """Each spec endpoint must return a valid serialized agentspec, not an error fallback."""
        response = await app_client.get(f"/v1/agentspec/specs/{name}", headers=auth_headers)
        assert response.status_code == 200
        assert "error" not in response.json()["spec"], f"spec {name!r} failed to serialize"

    @pytest.mark.anyio
    async def test_unauthenticated_rejected(self, app_client):
        """Request without auth headers is rejected."""
        response = await app_client.get("/v1/agentspec/specs/llm_only")
        assert response.status_code in (401, 403)
