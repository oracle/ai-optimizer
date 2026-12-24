"""Verified internal identity for in-process automation tool calls."""

from contextvars import ContextVar
from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True)
class JobPrincipal:
    user_id: UUID
    role: str
    username: str
    workspace: str
    job_id: UUID | None = None
    step_id: UUID | None = None


job_principal: ContextVar[JobPrincipal | None] = ContextVar("automation_job_principal", default=None)
