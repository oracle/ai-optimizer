"""Durable automation job API and queue contracts."""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import Field

from .schemas import DefinitionKind, StrictModel

JobStatus = Literal["QUEUED", "RUNNING", "CANCEL_REQUESTED", "SUCCEEDED", "FAILED", "CANCELLED"]
StepStatus = Literal["WAITING", "QUEUED", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED"]
AttemptStatus = Literal["RUNNING", "SUCCEEDED", "FAILED", "INTERRUPTED", "CANCELLED"]


class JobSubmit(StrictModel):
    target_definition_id: str = Field(min_length=1, max_length=64)
    target_revision: int | None = Field(default=None, gt=0)
    input: dict[str, Any] = Field(default_factory=dict)
    notify_states: tuple[Literal["SUCCEEDED", "FAILED", "CANCELLED"], ...] = ()
    use_agent_memory: bool = True


class QueueEnvelope(StrictModel):
    version: Literal[1] = 1
    job_id: UUID
    step_id: UUID
    evaluation_id: UUID | None = None


class JobStep(StrictModel):
    step_id: UUID
    node_name: str
    definition_id: str
    revision: int
    status: StepStatus
    input: dict[str, Any]
    output: dict[str, Any] | None
    error: dict[str, Any] | None
    attempt_count: int
    created: datetime
    queued: datetime | None
    started: datetime | None
    finished: datetime | None


class JobAttempt(StrictModel):
    attempt_id: UUID
    step_id: UUID
    attempt_number: int
    worker_id: str
    queue_message_id: str | None
    status: AttemptStatus
    usage: dict[str, Any] | None
    error: dict[str, Any] | None
    started: datetime
    finished: datetime | None


class JobEvaluation(StrictModel):
    evaluation_id: UUID
    step_id: UUID
    definition_id: str
    revision: int
    status: Literal["QUEUED", "SUCCEEDED", "FAILED"]
    report: dict[str, Any] | None
    created: datetime
    finished: datetime | None


class JobSummary(StrictModel):
    job_id: UUID
    submitted_by_user_id: UUID
    target_definition_id: str
    target_revision: int
    target_kind: DefinitionKind
    status: JobStatus
    cancel_requested: bool
    rerun_of_job_id: UUID | None
    created: datetime
    queued: datetime | None
    started: datetime | None
    finished: datetime | None


class JobDetail(JobSummary):
    input: dict[str, Any]
    output: dict[str, Any] | None
    error: dict[str, Any] | None
    execution_snapshot: dict[str, Any]
    steps: tuple[JobStep, ...] = ()
    attempts: tuple[JobAttempt, ...] = ()
    evaluations: tuple[JobEvaluation, ...] = ()
    event_retention_days: int = 0
    artifact_retention_days: int = 0


class JobEvent(StrictModel):
    event_sequence: int
    event_id: UUID
    job_id: UUID
    step_id: UUID | None
    event_type: str
    payload: dict[str, Any]
    created: datetime


class JobArtifact(StrictModel):
    artifact_id: UUID
    job_id: UUID
    step_id: UUID | None
    attempt_id: UUID | None = None
    sha256: str | None = None
    name: str
    media_type: str
    size_bytes: int
    created: datetime


class JobArtifactContent(JobArtifact):
    content: str


class WorkerAvailability(StrictModel):
    available: bool
    ready_workers: int
    capacity: int
    active_tasks: int
    exception_messages: int


class JobList(StrictModel):
    jobs: tuple[JobSummary, ...]
    workers: WorkerAvailability
