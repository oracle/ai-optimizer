"""Expose an approved sandbox as a task-scoped agent tool."""

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from ..schemas import ExecutionProfileDefinition
from .base import RunnerError, RunnerRequest, cleanup_or_defer, execution_identity
from .config import configured_runner


class SandboxInput(BaseModel):
    command: list[str] = Field(min_length=1, max_length=64, description="Executable followed by arguments.")
    stdin: str = Field(default="", max_length=1_000_000, description="Text supplied on standard input.")


def sandbox_tool(profile: ExecutionProfileDefinition) -> StructuredTool:
    """Create a tool restricted to the task's frozen execution profile."""

    async def run(command: list[str], stdin: str = "") -> dict:
        identity = execution_identity.get()
        if identity is None:
            raise RunnerError("Missing job execution identity")
        runner = configured_runner(profile)
        request = RunnerRequest(
            identity.job_id, identity.step_id, identity.attempt_id, profile, tuple(command), stdin.encode("utf-8")
        )
        handle = await runner.create(request)
        try:
            result = await runner.execute(handle, request)
        finally:
            await cleanup_or_defer(runner, handle)
        return {
            "exit_code": result.exit_code,
            "stdout": result.logs.decode("utf-8", errors="replace")[:1_000_000],
            "stderr": result.stderr.decode("utf-8", errors="replace")[:1_000_000],
        }

    return StructuredTool.from_function(
        coroutine=run,
        name="sandbox_execute",
        args_schema=SandboxInput,
        description=(
            "Execute a command in the task's sandbox with operator-restricted network and no deployment credentials."
            if profile.network == "restricted"
            else "Execute a command in the task's sandbox without network or deployment credentials."
        ),
    )
