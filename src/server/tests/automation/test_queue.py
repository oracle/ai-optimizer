"""Tests for Oracle Transactional Event Queue initialization."""

from unittest.mock import AsyncMock, patch

import pytest

from server.app.automation.queue import initialize_work_queues


@pytest.mark.unit
async def test_initialize_work_queues_owns_idempotent_queue_setup():
    conn = AsyncMock()

    with patch("server.app.automation.queue.execute_sql", new_callable=AsyncMock) as execute:
        await initialize_work_queues(conn)

    execute.assert_awaited_once()
    call = execute.await_args
    assert call is not None
    called_conn, sql = call.args
    assert called_conn is conn
    assert call.kwargs["ignored_error_codes"] == frozenset()
    assert sql.count("DBMS_AQADM.CREATE_TRANSACTIONAL_EVENT_QUEUE") == 1
    assert "DBMS_AQADM.CREATE_EQ_EXCEPTION_QUEUE" in sql
    assert "DBMS_AQADM.START_QUEUE" in sql
    for queue_name in (
        "AIO_JOB_WORK_QUEUE",
        "AIO_JOB_WORK_EXCEPTION_QUEUE",
        "AIO_JOB_EVALUATION_QUEUE",
        "AIO_JOB_EVAL_EXCEPTION_QUEUE",
        "AIO_SCHEDULE_TICK_QUEUE",
        "AIO_SCHEDULE_TICK_EXCEPTION",
    ):
        assert queue_name in sql
