"""Tests for idempotent factory automation definitions."""

from unittest.mock import AsyncMock, patch

import pytest

from server.app.automation.factory import seed_factory_definitions
from server.app.automation.repository import DefinitionNotFoundError


@pytest.mark.unit
async def test_factory_seed_creates_missing_stable_definitions():
    with (
        patch(
            "server.app.automation.factory.repository.get_definition",
            new_callable=AsyncMock,
            side_effect=DefinitionNotFoundError("missing"),
        ) as get_definition,
        patch(
            "server.app.automation.factory.repository.create_definition",
            new_callable=AsyncMock,
        ) as create_definition,
    ):
        await seed_factory_definitions()

    assert get_definition.await_count == 3
    assert create_definition.await_count == 3
    ids = [call.kwargs["definition_id"] for call in create_definition.await_args_list]
    assert len(set(ids)) == 3
    assert all(definition_id.startswith("aio_agent_") for definition_id in ids)
    assert all(call.args[0].spec.metadata.provenance == "factory" for call in create_definition.await_args_list)


@pytest.mark.unit
async def test_factory_seed_does_not_duplicate_existing_definitions():
    with (
        patch("server.app.automation.factory.repository.get_definition", new_callable=AsyncMock),
        patch(
            "server.app.automation.factory.repository.create_definition", new_callable=AsyncMock
        ) as create_definition,
    ):
        await seed_factory_definitions()

    create_definition.assert_not_awaited()
