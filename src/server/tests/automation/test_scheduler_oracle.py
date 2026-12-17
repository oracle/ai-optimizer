"""Oracle Scheduler and automation schema integration."""

from datetime import UTC, datetime
from uuid import uuid4

import oracledb
import pytest

from server.app.automation.calendar import next_fire
from server.app.database.config import close_pool
from server.app.database.registry import init_core_database
from server.app.database.sql import execute_sql
from server.tests.conftest import make_core_db_config


@pytest.mark.integration
@pytest.mark.db
async def test_scheduler_and_schedule_schema_on_real_oracle(configure_db_env):
    del configure_db_env
    config = make_core_db_config()
    pool = await init_core_database(config)
    name = "AIO_TEST_" + uuid4().hex[:20].upper()
    try:
        async with pool.acquire() as conn:
            assert await next_fire(conn, "*/15 * * * *", "UTC", datetime(2026, 1, 1, 12, 1, tzinfo=UTC)) == datetime(
                2026, 1, 1, 12, 15, tzinfo=UTC
            )
            spring = await next_fire(conn, "30 1 * * *", "Europe/London", datetime(2026, 3, 29, 0, 0, tzinfo=UTC))
            fall = await next_fire(conn, "30 1 * * *", "Europe/London", datetime(2026, 10, 25, 0, 0, tzinfo=UTC))
            assert spring == datetime(2026, 3, 30, 0, 30, tzinfo=UTC)
            assert fall == datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
            after_fall = await next_fire(conn, "30 1 * * *", "Europe/London", fall)
            assert after_fall == datetime(2026, 10, 25, 1, 30, tzinfo=UTC)
            rows = await execute_sql(
                conn,
                "SELECT table_name FROM user_tables WHERE table_name IN "
                "('AIO_SCHEDULES','AIO_SCHEDULE_FIRES','AIO_NOTIFICATIONS')",
            )
            assert rows and {row[0] for row in rows} == {"AIO_SCHEDULES", "AIO_SCHEDULE_FIRES", "AIO_NOTIFICATIONS"}
            errors = await execute_sql(conn, "SELECT text FROM user_errors WHERE name = 'AIO_JOB_NOTIFY_TERMINAL'")
            assert not errors
            async with conn.cursor() as cursor:
                next_date = cursor.var(oracledb.DB_TYPE_VARCHAR, size=100)
                await cursor.execute(
                    """
                    DECLARE
                        next_run TIMESTAMP WITH TIME ZONE;
                    BEGIN
                        DBMS_SCHEDULER.EVALUATE_CALENDAR_STRING(
                            'FREQ=DAILY;BYHOUR=1;BYMINUTE=30;BYSECOND=0',
                            FROM_TZ(TIMESTAMP '2026-03-28 00:00:00', 'Europe/London'),
                            FROM_TZ(TIMESTAMP '2026-03-29 00:00:00', 'Europe/London'),
                            next_run
                        );
                        :next_date := TO_CHAR(next_run AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS');
                    END;
                    """,
                    {"next_date": next_date},
                )
                assert next_date.getvalue() is not None
                try:
                    await cursor.execute(
                        "BEGIN DBMS_SCHEDULER.CREATE_JOB(job_name => :name, job_type => 'PLSQL_BLOCK', "
                        "job_action => 'BEGIN NULL; END;', enabled => FALSE, auto_drop => FALSE); END;",
                        {"name": name},
                    )
                    await cursor.execute("BEGIN DBMS_SCHEDULER.RUN_JOB(:name, TRUE); END;", {"name": name})
                finally:
                    await cursor.execute(
                        "BEGIN DBMS_SCHEDULER.DROP_JOB(:name, force => TRUE); "
                        "EXCEPTION WHEN OTHERS THEN IF SQLCODE != -27475 THEN RAISE; END IF; END;",
                        {"name": name},
                    )
    finally:
        await close_pool(pool)
