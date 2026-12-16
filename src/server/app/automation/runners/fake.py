"""In-memory runner for testing orchestration without a container runtime."""

from uuid import uuid4

from ..schemas import ExecutionLimits
from .base import RunnerError, RunnerRequest, RunnerResult, validate_request


class FakeRunner:
    def __init__(self, result: RunnerResult, maxima: ExecutionLimits | None = None) -> None:
        self.result = result
        self.maxima = maxima or ExecutionLimits()
        self.requests: dict[str, RunnerRequest] = {}
        self.cancelled: set[str] = set()

    async def create(self, request: RunnerRequest) -> str:
        validate_request(request, self.maxima)
        handle = str(uuid4())
        self.requests[handle] = request
        return handle

    async def execute(self, handle: str, request: RunnerRequest) -> RunnerResult:
        if self.requests.get(handle) != request or handle in self.cancelled:
            raise RunnerError("Sandbox is unavailable or its request changed")
        return self.result

    async def cancel(self, handle: str) -> None:
        if handle in self.requests:
            self.cancelled.add(handle)

    async def cleanup(self, handle: str) -> None:
        self.requests.pop(handle, None)
        self.cancelled.discard(handle)
