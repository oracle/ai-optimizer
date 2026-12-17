"""Sandbox resources are retained until the result is durably committed."""

from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from server.app.automation.job_schemas import QueueEnvelope
from server.app.automation.runners.base import cleanup_or_defer
from server.app.automation.worker import AutomationWorker, ClaimedStep


@pytest.mark.parametrize("commit_fails", [False, True])
async def test_cleanup_waits_for_publication(monkeypatch, commit_fails):
    job, step, attempt = uuid4(), uuid4(), uuid4()
    worker = AutomationWorker(concurrency=1)
    claimed = ClaimedStep(job, step, attempt, 1, "task", {}, {})
    runner: Any = type("Runner", (), {"cleanup": AsyncMock()})()
    monkeypatch.setattr(worker, "_claim", AsyncMock(return_value=claimed))

    async def execute(_claimed):
        await cleanup_or_defer(runner, "sandbox")
        runner.cleanup.assert_not_awaited()
        return None, None

    async def finish(*_args, **_kwargs):
        runner.cleanup.assert_not_awaited()
        if commit_fails:
            raise ConnectionError("database unavailable")

    monkeypatch.setattr(worker, "_execute_with_cancellation", execute)
    monkeypatch.setattr(worker, "_publish_with_retry", finish)
    envelope = QueueEnvelope(job_id=job, step_id=step)
    if commit_fails:
        with pytest.raises(ConnectionError):
            await worker.process_message(cast(Any, None), envelope, b"id")
        runner.cleanup.assert_not_awaited()
    else:
        await worker.process_message(cast(Any, None), envelope, b"id")
        runner.cleanup.assert_awaited_once_with("sandbox")


async def test_publication_retries_only_with_intact_savepoint(monkeypatch):
    import oracledb

    worker = AutomationWorker(concurrency=1)
    claimed = ClaimedStep(uuid4(), uuid4(), uuid4(), 1, "task", {}, {})
    sql = AsyncMock()
    finish = AsyncMock(side_effect=[oracledb.OperationalError("transient"), None])
    monkeypatch.setattr("server.app.automation.worker.execute_sql", sql)
    monkeypatch.setattr(worker, "_finish", finish)
    await worker._publish_with_retry(cast(Any, None), claimed, result=None, failure=None)
    assert finish.await_count == 2
    assert "SAVEPOINT" in sql.await_args_list[0].args[1]
    assert "ROLLBACK TO SAVEPOINT" in sql.await_args_list[1].args[1]


async def test_capacity_requeues_without_counting_as_delivery_failure(monkeypatch):
    from server.app.automation.worker import JobCapacityExceeded

    worker = AutomationWorker(concurrency=1)
    monkeypatch.setattr(worker, "_claim", AsyncMock(side_effect=JobCapacityExceeded()))
    enqueue = AsyncMock()
    monkeypatch.setattr("server.app.automation.worker.enqueue_work", enqueue)
    conn: Any = type("Connection", (), {"commit": AsyncMock()})()
    envelope = QueueEnvelope(job_id=uuid4(), step_id=uuid4())
    await worker.process_message(cast(Any, conn), envelope, b"id")
    enqueue.assert_awaited_once_with(conn, envelope, delay_seconds=1)
    conn.commit.assert_awaited_once()
