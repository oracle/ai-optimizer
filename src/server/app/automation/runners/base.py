"""Contracts for isolated automation execution."""

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Protocol
from uuid import UUID, uuid4

from ..schemas import ExecutionLimits, ExecutionProfileDefinition


class RunnerError(RuntimeError):
    """A sandbox could not safely start or complete."""


class RunnerOutputLimit(RunnerError):
    """The sandbox exceeded its configured output limit."""


@dataclass(frozen=True)
class ExecutionIdentity:
    job_id: UUID
    step_id: UUID
    attempt_id: UUID


execution_identity: ContextVar[ExecutionIdentity | None] = ContextVar("automation_execution_identity", default=None)
log_sink: ContextVar[Callable[[UUID, str], Awaitable[None]] | None] = ContextVar(
    "automation_sandbox_log_sink", default=None
)


@dataclass(frozen=True)
class RunnerRequest:
    job_id: UUID
    step_id: UUID
    attempt_id: UUID
    profile: ExecutionProfileDefinition
    command: tuple[str, ...]
    stdin: bytes = b""
    run_id: UUID = field(default_factory=uuid4)


@dataclass(frozen=True)
class RunnerResult:
    exit_code: int
    logs: bytes
    stderr: bytes = b""


class Runner(Protocol):
    async def create(self, request: RunnerRequest) -> str: ...

    async def execute(self, handle: str, request: RunnerRequest) -> RunnerResult: ...

    async def cancel(self, handle: str) -> None: ...

    async def cleanup(self, handle: str) -> None: ...


deferred_cleanup: ContextVar[list[tuple[Runner, str]] | None] = ContextVar("automation_deferred_cleanup", default=None)


async def cleanup_or_defer(runner: Runner, handle: str) -> None:
    """Retain attempt resources until the worker commits its terminal result."""
    pending = deferred_cleanup.get()
    if pending is None:
        await runner.cleanup(handle)
    else:
        pending.append((runner, handle))


def validate_request(request: RunnerRequest, maxima: ExecutionLimits) -> None:
    """Enforce the operator's resource ceilings before invoking a runtime."""
    if not request.command or any(not part or "\x00" in part for part in request.command):
        raise RunnerError("A nonempty sandbox command is required")
    if len(request.command) > 64 or sum(len(part.encode("utf-8")) for part in request.command) > 65_536:
        raise RunnerError("Sandbox command exceeds the configured limit")
    if len(request.stdin) > 1024 * 1024:
        raise RunnerError("Sandbox input exceeds the 1 MB limit")
    for limit_name in type(maxima).model_fields:
        if getattr(request.profile.limits, limit_name) > getattr(maxima, limit_name):
            raise RunnerError(f"Sandbox {limit_name} exceeds the configured maximum")
