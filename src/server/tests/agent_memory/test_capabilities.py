"""Tests for Agent Memory database capability checks."""

from unittest.mock import AsyncMock, MagicMock, patch

import oracledb
import pytest

from server.app.agent_memory.capabilities import (
    AgentMemoryCapabilityError,
    inspect_vector_capability,
    require_agent_memory_baseline,
)


@pytest.mark.unit
async def test_baseline_accepts_agent_memory_database_version():
    with patch(
        "server.app.agent_memory.capabilities.execute_sql",
        new_callable=AsyncMock,
        return_value=[("23.4.0.0.0",)],
    ):
        version = await require_agent_memory_baseline(MagicMock())

    assert version == "23.4.0.0.0"


@pytest.mark.unit
@pytest.mark.parametrize("rows", [[], None, [("23.3.0.0.0",)], [("unknown",)]])
async def test_baseline_rejects_missing_or_unsupported_capability(rows):
    with (
        patch(
            "server.app.agent_memory.capabilities.execute_sql",
            new_callable=AsyncMock,
            return_value=rows,
        ),
        pytest.raises(AgentMemoryCapabilityError, match="persistence and keyword retrieval"),
    ):
        await require_agent_memory_baseline(MagicMock())


@pytest.mark.unit
async def test_vector_capability_is_checked_separately_from_keyword_baseline():
    with patch(
        "server.app.agent_memory.capabilities.execute_sql",
        new_callable=AsyncMock,
        side_effect=[[("26.1.0.0.0",)], [("23.4.0.0.0",)]],
    ) as execute:
        capabilities = await inspect_vector_capability(MagicMock())

    assert execute.await_count == 2
    assert capabilities.keyword_available is True
    assert capabilities.vector_available is True
    assert capabilities.vector_unavailable_reason is None


@pytest.mark.unit
async def test_vector_capability_reports_unavailable_compatible_setting():
    with patch(
        "server.app.agent_memory.capabilities.execute_sql",
        new_callable=AsyncMock,
        side_effect=[[("26.1.0.0.0",)], [("23.3.0.0.0",)]],
    ):
        capabilities = await inspect_vector_capability(MagicMock())

    assert capabilities.keyword_available is True
    assert capabilities.vector_available is False
    assert capabilities.vector_unavailable_reason == (
        "CORE database vector capability is unavailable or cannot be verified"
    )


@pytest.mark.unit
async def test_vector_capability_sanitizes_catalog_access_failure():
    with patch(
        "server.app.agent_memory.capabilities.execute_sql",
        new_callable=AsyncMock,
        side_effect=[[("26.1.0.0.0",)], oracledb.DatabaseError("not authorized")],
    ):
        capabilities = await inspect_vector_capability(MagicMock())

    assert capabilities.keyword_available is True
    assert capabilities.vector_available is False
    assert "not authorized" not in (capabilities.vector_unavailable_reason or "")
