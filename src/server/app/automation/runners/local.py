"""Local Podman execution with a disabled network."""

import asyncio
import json
import re
from uuid import UUID

from server.app.automation.telemetry import operation
from server.app.database.sql import execute_sql

from ..schemas import ExecutionLimits
from .base import RunnerError, RunnerOutputLimit, RunnerRequest, RunnerResult, log_sink, validate_request

_HANDLE = re.compile(r"aio-[0-9a-f]{32}-[0-9a-f]{32}-[0-9a-f]{32}-[0-9a-f]{32}\Z")


class PodmanRunner:
    """Run isolated commands without passing host paths or ambient credentials."""

    def __init__(self, maxima: ExecutionLimits, *, executable: str = "podman") -> None:
        self._maxima = maxima
        self._executable = executable
        self._requests: dict[str, RunnerRequest] = {}

    async def _control(self, *args: str) -> tuple[int, bytes]:
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                self._executable, *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
            )
            async with asyncio.timeout(30):
                output, _ = await process.communicate()
        except BaseException as exc:
            if process is not None and process.returncode is None:
                process.kill()
                await process.wait()
            if isinstance(exc, (OSError, TimeoutError)):
                raise RunnerError("Podman control operation failed") from exc
            raise
        if len(output) > 4 * 1024 * 1024:
            raise RunnerError("Podman control output exceeds its limit")
        return process.returncode or 0, output

    @staticmethod
    def _handle(handle: str) -> str:
        if not _HANDLE.fullmatch(handle):
            raise RunnerError("Invalid sandbox handle")
        return handle

    @operation("runner.local.create")
    async def create(self, request: RunnerRequest) -> str:
        validate_request(request, self._maxima)
        profile = request.profile
        if profile.runner != "local" or profile.network != "disabled" or profile.secret_references:
            raise RunnerError("This runner requires a local profile without network or secrets")
        limits = profile.limits
        handle = f"aio-{request.job_id.hex}-{request.step_id.hex}-{request.attempt_id.hex}-{request.run_id.hex}"
        code, _ = await self._control(
            "create",
            "--name",
            handle,
            "--interactive",
            "--pull=never",
            "--network=none",
            "--read-only",
            "--env",
            "PATH=/usr/local/bin:/usr/bin:/bin",
            "--cap-drop=all",
            "--security-opt=no-new-privileges",
            "--user=65532:65532",
            "--pids-limit",
            str(limits.processes),
            "--cpus",
            str(limits.cpu),
            "--memory",
            f"{limits.memory_mb}m",
            "--memory-swap",
            f"{limits.memory_mb}m",
            "--tmpfs",
            f"/workspace:rw,nosuid,nodev,noexec,size={limits.workspace_mb}m,mode=1777",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,noexec,size=64m,mode=1777",
            "--workdir",
            "/workspace",
            "--label",
            f"ai-optimizer.job={request.job_id}",
            "--label",
            f"ai-optimizer.step={request.step_id}",
            "--label",
            f"ai-optimizer.attempt={request.attempt_id}",
            "--entrypoint",
            request.command[0],
            profile.image,
            *request.command[1:],
        )
        if code:
            raise RunnerError("Podman could not create the sandbox")
        self._requests[handle] = request
        return handle

    async def execute(self, handle: str, request: RunnerRequest) -> RunnerResult:
        self._handle(handle)
        validate_request(request, self._maxima)
        if self._requests.get(handle) != request:
            raise RunnerError("Sandbox request does not match its creation request")
        process = await asyncio.create_subprocess_exec(
            self._executable,
            "start",
            "--attach",
            "--interactive",
            handle,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert process.stdin is not None and process.stdout is not None and process.stderr is not None
        stdout, stderr = bytearray(), bytearray()

        async def collect(stream: asyncio.StreamReader, destination: bytearray) -> None:
            while chunk := await stream.read(65536):
                destination.extend(chunk)
                if len(stdout) + len(stderr) > request.profile.limits.output_mb * 1024 * 1024:
                    raise RunnerOutputLimit("Sandbox output exceeds the configured limit")
                sink = log_sink.get()
                if destination is stderr and sink is not None:
                    await sink(request.run_id, chunk.decode("utf-8", errors="replace"))

        async def supply_input() -> None:
            assert process.stdin is not None
            try:
                process.stdin.write(request.stdin)
                await process.stdin.drain()
            finally:
                process.stdin.close()

        try:
            async with asyncio.timeout(request.profile.limits.timeout_seconds):
                readers = [
                    asyncio.create_task(collect(process.stdout, stdout)),
                    asyncio.create_task(collect(process.stderr, stderr)),
                    asyncio.create_task(supply_input()),
                ]
                try:
                    await asyncio.gather(*readers)
                finally:
                    for reader in readers:
                        if not reader.done():
                            reader.cancel()
                    await asyncio.gather(*readers, return_exceptions=True)
                code = await process.wait()
            return RunnerResult(exit_code=code, logs=bytes(stdout), stderr=bytes(stderr))
        except BaseException:
            try:
                await self.cancel(handle)
            finally:
                if process.returncode is None:
                    process.kill()
                await process.wait()
            raise

    async def cancel(self, handle: str) -> None:
        await self._control("kill", self._handle(handle))

    async def cleanup(self, handle: str) -> None:
        await self._control("rm", "--force", self._handle(handle))
        self._requests.pop(handle, None)

    async def reconcile(self, conn) -> int:
        """Remove labeled sandboxes only after Oracle records their attempt as terminal."""
        code, output = await self._control("ps", "--all", "--filter", "label=ai-optimizer.attempt", "--format", "json")
        if code:
            raise RunnerError("Podman could not list sandbox resources")
        try:
            resources = json.loads(output)
        except ValueError as exc:
            raise RunnerError("Podman returned an invalid resource list") from exc
        removed = 0
        for resource in resources:
            labels = resource.get("Labels") or {}
            names = resource.get("Names") or []
            if isinstance(names, str):
                names = [names]
            try:
                job_id = UUID(labels["ai-optimizer.job"])
                step_id = UUID(labels["ai-optimizer.step"])
                attempt_id = UUID(labels["ai-optimizer.attempt"])
            except (ValueError, KeyError, TypeError):
                continue
            prefix = f"aio-{job_id.hex}-{step_id.hex}-{attempt_id.hex}-"
            matching = [
                name for name in names if isinstance(name, str) and name.startswith(prefix) and _HANDLE.fullmatch(name)
            ]
            if len(matching) != 1:
                continue
            rows = await execute_sql(
                conn,
                "SELECT a.status FROM aio_job_attempts a JOIN aio_job_steps s ON s.step_id = a.step_id "
                "WHERE a.attempt_id = :attempt_id AND s.step_id = :step_id AND s.job_id = :job_id",
                {"attempt_id": attempt_id.bytes, "step_id": step_id.bytes, "job_id": job_id.bytes},
                max_rows=1,
            )
            if rows and str(rows[0][0]).upper() in {"SUCCEEDED", "FAILED", "INTERRUPTED", "CANCELLED"}:
                result, _ = await self._control("rm", "--force", matching[0])
                removed += result == 0
        return removed
