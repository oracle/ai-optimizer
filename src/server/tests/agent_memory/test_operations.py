"""Tests for bounded Agent Memory operational diagnostics."""

import asyncio

import pytest

from server.app.agent_memory.operations import run_memory_operation


@pytest.mark.unit
async def test_operation_timeout_is_bounded_and_content_free(caplog):
    async def blocked():
        await asyncio.Event().wait()

    with pytest.raises(TimeoutError), caplog.at_level("WARNING"):
        await run_memory_operation("history_read", blocked, timeout=0.01)

    assert "phase=history_read" in caplog.text
    assert "category=TimeoutError" in caplog.text


@pytest.mark.unit
async def test_operation_records_result_count_without_result_content(caplog):
    async def completed():
        return ["private-memory-value"]

    with caplog.at_level("INFO"):
        assert await run_memory_operation("search", completed) == ["private-memory-value"]

    assert "result_count=1" in caplog.text
    assert "private-memory-value" not in caplog.text
    record = next(record for record in caplog.records if getattr(record, "memory_phase", None) == "search")
    assert getattr(record, "memory_outcome", None) == "success"
    assert getattr(record, "memory_result_count", None) == 1
