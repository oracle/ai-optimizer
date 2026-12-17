"""Bounded cleanup of terminal automation history."""

from server.app.database.sql import execute_sql


async def prune_history(conn, *, events_days: int, artifacts_days: int, jobs_days: int) -> None:
    """Delete bounded batches of expired history; zero days disables each policy."""
    for table, days in (("aio_job_events", events_days), ("aio_job_artifacts", artifacts_days)):
        if not days:
            continue
        await execute_sql(
            conn,
            f"DELETE FROM {table} WHERE created < SYSTIMESTAMP - NUMTODSINTERVAL(:days, 'DAY') "
            "AND job_id IN (SELECT job_id FROM aio_jobs WHERE status IN ('SUCCEEDED', 'FAILED', 'CANCELLED')) "
            "AND ROWNUM <= 1000",
            {"days": days},
            ignored_error_codes=frozenset(),
        )
    if jobs_days:
        async with conn.cursor() as cursor:
            await cursor.execute(
                "SELECT j.job_id FROM aio_jobs j WHERE j.status IN ('SUCCEEDED','FAILED','CANCELLED') "
                "AND j.finished < SYSTIMESTAMP - NUMTODSINTERVAL(:days, 'DAY') AND NOT EXISTS "
                "(SELECT 1 FROM aio_job_evaluations e WHERE e.job_id=j.job_id AND e.status='QUEUED') "
                "FOR UPDATE SKIP LOCKED",
                {"days": jobs_days},
            )
            rows = await cursor.fetchmany(1000)
        for (job_id,) in rows:
            await execute_sql(
                conn,
                "DELETE FROM aio_automation_requests WHERE operation='job' AND REPLACE(result_id, '-', '')=:job_id",
                {"job_id": bytes(job_id).hex()},
                ignored_error_codes=frozenset(),
            )
            await execute_sql(
                conn, "DELETE FROM aio_jobs WHERE job_id=:job_id", {"job_id": job_id}, ignored_error_codes=frozenset()
            )
