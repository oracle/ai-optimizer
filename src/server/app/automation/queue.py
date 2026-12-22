"""Oracle Transactional Event Queue integration for automation work."""

import json
import math
from typing import Any, cast

import oracledb

from server.app.database.sql import execute_sql

from .job_schemas import QueueEnvelope

WORK_QUEUE = "AIO_JOB_WORK_QUEUE"
EXCEPTION_QUEUE = "AIO_JOB_WORK_EXCEPTION_QUEUE"
EVALUATION_QUEUE = "AIO_JOB_EVALUATION_QUEUE"
EVALUATION_EXCEPTION_QUEUE = "AIO_JOB_EVAL_EXCEPTION_QUEUE"
SCHEDULE_QUEUE = "AIO_SCHEDULE_TICK_QUEUE"
SCHEDULE_EXCEPTION_QUEUE = "AIO_SCHEDULE_TICK_EXCEPTION"


class WorkQueueUnavailable(RuntimeError):
    """Raised when the required TXEventQ is absent or unusable."""


async def initialize_work_queues(conn: oracledb.AsyncConnection) -> None:
    """Create and start the application-owned TXEventQs when needed."""
    await execute_sql(
        conn,
        """
        DECLARE
            l_queue_count PLS_INTEGER;
            l_enqueue_enabled VARCHAR2(8);
            l_dequeue_enabled VARCHAR2(8);
        BEGIN
            FOR queue_config IN (
                SELECT 'AIO_JOB_WORK_QUEUE' AS queue_name,
                       'AIO_JOB_WORK_EXCEPTION_QUEUE' AS exception_name,
                       'AI Optimizer durable automation work' AS queue_comment
                  FROM dual
                UNION ALL
                SELECT 'AIO_JOB_EVALUATION_QUEUE', 'AIO_JOB_EVAL_EXCEPTION_QUEUE', NULL FROM dual
                UNION ALL
                SELECT 'AIO_SCHEDULE_TICK_QUEUE', 'AIO_SCHEDULE_TICK_EXCEPTION', NULL FROM dual
            ) LOOP
                SELECT COUNT(*) INTO l_queue_count
                  FROM user_queues
                 WHERE name = queue_config.queue_name;

                IF l_queue_count = 0 THEN
                    BEGIN
                        DBMS_AQADM.CREATE_TRANSACTIONAL_EVENT_QUEUE(
                            queue_name => queue_config.queue_name,
                            queue_payload_type => 'RAW',
                            multiple_consumers => FALSE,
                            max_retries => 3,
                            comment => queue_config.queue_comment
                        );
                    EXCEPTION WHEN OTHERS THEN
                        SELECT COUNT(*) INTO l_queue_count
                          FROM user_queues
                         WHERE name = queue_config.queue_name;
                        IF l_queue_count = 0 THEN
                            RAISE;
                        END IF;
                    END;
                END IF;

                SELECT COUNT(*) INTO l_queue_count
                  FROM user_queues
                 WHERE name = queue_config.exception_name;

                IF l_queue_count = 0 THEN
                    BEGIN
                        DBMS_AQADM.CREATE_EQ_EXCEPTION_QUEUE(
                            queue_name => queue_config.queue_name,
                            exception_queue_name => queue_config.exception_name
                        );
                    EXCEPTION WHEN OTHERS THEN
                        SELECT COUNT(*) INTO l_queue_count
                          FROM user_queues
                         WHERE name = queue_config.exception_name;
                        IF l_queue_count = 0 THEN
                            RAISE;
                        END IF;
                    END;
                END IF;

                SELECT enqueue_enabled, dequeue_enabled
                  INTO l_enqueue_enabled, l_dequeue_enabled
                  FROM user_queues
                 WHERE name = queue_config.queue_name;

                IF TRIM(l_enqueue_enabled) <> 'YES' OR TRIM(l_dequeue_enabled) <> 'YES' THEN
                    BEGIN
                        DBMS_AQADM.START_QUEUE(queue_name => queue_config.queue_name);
                    EXCEPTION WHEN OTHERS THEN
                        SELECT enqueue_enabled, dequeue_enabled
                          INTO l_enqueue_enabled, l_dequeue_enabled
                          FROM user_queues
                         WHERE name = queue_config.queue_name;
                        IF TRIM(l_enqueue_enabled) <> 'YES' OR TRIM(l_dequeue_enabled) <> 'YES' THEN
                            RAISE;
                        END IF;
                    END;
                END IF;
            END LOOP;
        END;
        """,
        ignored_error_codes=frozenset(),
    )


async def verify_work_queue(conn: oracledb.AsyncConnection) -> None:
    """Fail with an actionable error unless both persistent queues are started."""
    rows = await execute_sql(
        conn,
        """
        SELECT name, queue_type, enqueue_enabled, dequeue_enabled
          FROM user_queues
         WHERE name IN (:work_queue, :exception_queue, :evaluation_queue, :evaluation_exception_queue,
                        :schedule_queue, :schedule_exception_queue)
        """,
        binds={
            "work_queue": WORK_QUEUE,
            "exception_queue": EXCEPTION_QUEUE,
            "evaluation_queue": EVALUATION_QUEUE,
            "evaluation_exception_queue": EVALUATION_EXCEPTION_QUEUE,
            "schedule_queue": SCHEDULE_QUEUE,
            "schedule_exception_queue": SCHEDULE_EXCEPTION_QUEUE,
        },
    )
    queues = {str(row[0]).upper(): row for row in rows or []}
    missing = sorted(
        {
            WORK_QUEUE,
            EXCEPTION_QUEUE,
            EVALUATION_QUEUE,
            EVALUATION_EXCEPTION_QUEUE,
            SCHEDULE_QUEUE,
            SCHEDULE_EXCEPTION_QUEUE,
        }
        - set(queues)
    )
    if missing:
        raise WorkQueueUnavailable("Automation TXEventQ bootstrap is incomplete; missing " + ", ".join(missing))
    work = queues[WORK_QUEUE]
    if str(work[1]).upper() != "NORMAL_QUEUE":
        raise WorkQueueUnavailable(f"{WORK_QUEUE} is not a normal persistent queue")
    if str(work[2]).strip().upper() != "YES" or str(work[3]).strip().upper() != "YES":
        raise WorkQueueUnavailable(f"{WORK_QUEUE} must be started for enqueue and dequeue")
    exception = queues[EXCEPTION_QUEUE]
    if str(exception[1]).upper() != "EXCEPTION_QUEUE" or str(exception[3]).strip().upper() != "YES":
        raise WorkQueueUnavailable(f"{EXCEPTION_QUEUE} must be an enabled exception queue")
    evaluation = queues[EVALUATION_QUEUE]
    if str(evaluation[1]).upper() != "NORMAL_QUEUE" or any(
        str(value).strip().upper() != "YES" for value in evaluation[2:4]
    ):
        raise WorkQueueUnavailable(f"{EVALUATION_QUEUE} must be started for enqueue and dequeue")
    exception = queues[EVALUATION_EXCEPTION_QUEUE]
    if str(exception[1]).upper() != "EXCEPTION_QUEUE" or str(exception[3]).strip().upper() != "YES":
        raise WorkQueueUnavailable(f"{EVALUATION_EXCEPTION_QUEUE} must be an enabled exception queue")
    schedule = queues[SCHEDULE_QUEUE]
    if str(schedule[1]).upper() != "NORMAL_QUEUE" or any(
        str(value).strip().upper() != "YES" for value in schedule[2:4]
    ):
        raise WorkQueueUnavailable(f"{SCHEDULE_QUEUE} must be started for enqueue and dequeue")
    exception = queues[SCHEDULE_EXCEPTION_QUEUE]
    if str(exception[1]).upper() != "EXCEPTION_QUEUE" or str(exception[3]).strip().upper() != "YES":
        raise WorkQueueUnavailable(f"{SCHEDULE_EXCEPTION_QUEUE} must be an enabled exception queue")
    scheduler = await execute_sql(
        conn, "SELECT enabled FROM user_scheduler_jobs WHERE job_name='AIO_SCHEDULE_TICK'", max_rows=1
    )
    if not scheduler or str(scheduler[0][0]).upper() != "TRUE":
        raise WorkQueueUnavailable("The AIO_SCHEDULE_TICK Oracle Scheduler job must be enabled")
    try:
        await execute_sql(
            conn,
            "DECLARE options SYS.DBMS_AQ.ENQUEUE_OPTIONS_T; BEGIN options.visibility := SYS.DBMS_AQ.ON_COMMIT; END;",
            ignored_error_codes=frozenset(),
        )
    except oracledb.DatabaseError as exc:
        raise WorkQueueUnavailable("Grant EXECUTE ON SYS.DBMS_AQ to the runtime database identity") from exc


async def _exception_queue_name(conn: oracledb.AsyncConnection, name: str) -> str:
    rows = await execute_sql(
        conn,
        "SELECT SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA') FROM DUAL",
        max_rows=1,
    )
    if not rows or not rows[0][0]:
        raise WorkQueueUnavailable("The current database schema could not be resolved")
    return f"{str(rows[0][0]).upper()}.{name}"


async def enqueue_work(
    conn: oracledb.AsyncConnection,
    envelope: QueueEnvelope,
    *,
    delay_seconds: float = 0,
) -> bytes | None:
    """Enqueue a small persistent RAW envelope in the caller's transaction."""
    is_evaluation = envelope.evaluation_id is not None
    queue = cast(oracledb.AsyncQueue, conn.queue(EVALUATION_QUEUE if is_evaluation else WORK_QUEUE))
    queue.enqoptions.visibility = oracledb.ENQ_ON_COMMIT
    payload = envelope.model_dump_json(exclude_none=True).encode("utf-8")
    properties = conn.msgproperties(payload=payload)
    properties.exceptionq = await _exception_queue_name(
        conn, EVALUATION_EXCEPTION_QUEUE if is_evaluation else EXCEPTION_QUEUE
    )
    properties.delay = max(0, math.ceil(delay_seconds))
    await cast(Any, queue.enqone)(properties)
    return bytes(properties.msgid) if properties.msgid is not None else None


def decode_envelope(payload: bytes | str | None) -> QueueEnvelope:
    """Validate a dequeued RAW message without trusting queue contents."""
    if payload is None:
        raise ValueError("Automation work message has no payload")
    raw = payload.decode("utf-8") if isinstance(payload, bytes) else payload
    value = json.loads(raw)
    return QueueEnvelope.model_validate(value)


def dequeue_queue(
    conn: oracledb.AsyncConnection, wait_seconds: int, *, evaluation: bool = False
) -> oracledb.AsyncQueue:
    """Return a competing-consumer queue configured for transactional ownership."""
    queue = cast(oracledb.AsyncQueue, conn.queue(EVALUATION_QUEUE if evaluation else WORK_QUEUE))
    queue.deqoptions.visibility = oracledb.DEQ_ON_COMMIT
    queue.deqoptions.wait = wait_seconds
    return queue


def dequeue_schedule_queue(conn: oracledb.AsyncConnection, wait_seconds: int) -> oracledb.AsyncQueue:
    queue = cast(oracledb.AsyncQueue, conn.queue(SCHEDULE_QUEUE))
    queue.deqoptions.visibility = oracledb.DEQ_ON_COMMIT
    queue.deqoptions.wait = wait_seconds
    return queue
