"""Authenticated API tests for durable automation jobs."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from server.app.automation import jobs
from server.app.automation.job_schemas import JobDetail

ADMIN_USER_ID = UUID("f4304c28-4bf6-5e7d-a284-33cc0a5a6c01")


def _queued_job() -> JobDetail:
    now = datetime.now(UTC)
    return JobDetail(
        job_id=uuid4(),
        submitted_by_user_id=ADMIN_USER_ID,
        target_definition_id=f"aio_agent_{'a' * 32}",
        target_revision=1,
        target_kind="agent",
        status="QUEUED",
        cancel_requested=False,
        rerun_of_job_id=None,
        created=now,
        queued=now,
        started=None,
        finished=None,
        input={"prompt": "hello"},
        output=None,
        error=None,
        execution_snapshot={"schema_version": 1},
    )


@pytest.mark.unit
async def test_submit_job_uses_verified_principal(app_client, auth_headers, monkeypatch):
    job = _queued_job()
    submit = AsyncMock(return_value=job)
    monkeypatch.setattr(jobs, "submit_job", submit)

    response = await app_client.post(
        "/v1/automation/jobs",
        headers=auth_headers,
        json={
            "target_definition_id": job.target_definition_id,
            "target_revision": 1,
            "input": {"prompt": "hello"},
        },
    )

    assert response.status_code == 202
    assert response.json()["job_id"] == str(job.job_id)
    await_args = submit.await_args
    assert await_args is not None
    assert await_args.args[1] == ADMIN_USER_ID
    assert await_args.args[2] == frozenset({"admin"})


@pytest.mark.unit
async def test_job_not_found_is_http_404(app_client, auth_headers, monkeypatch):
    monkeypatch.setattr(jobs, "get_job", AsyncMock(side_effect=jobs.JobNotFoundError("Job was not found")))

    response = await app_client.get(f"/v1/automation/jobs/{uuid4()}", headers=auth_headers)

    assert response.status_code == 404
    assert response.json() == {"detail": "Job was not found"}
