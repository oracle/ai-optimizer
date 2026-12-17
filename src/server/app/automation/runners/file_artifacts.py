"""Sandbox-side text artifact protocol with confined file reads."""

import json
from dataclasses import replace
from typing import Any

from .base import Runner, RunnerError, RunnerRequest, cleanup_or_defer

_COLLECTOR = r"""
import json, os, stat, subprocess, sys
p = json.load(sys.stdin)
result = subprocess.run(p["command"], input=p["input"].encode(), stdout=subprocess.PIPE)
if result.returncode:
    sys.exit(result.returncode)
files, total = [], 0
root = os.open("/workspace", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
try:
    for path in p["paths"]:
        parts = path.split("/")
        if not parts or any(part in ("", ".", "..") for part in parts):
            raise ValueError("invalid artifact path")
        parent = os.dup(root)
        try:
            for part in parts[:-1]:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                os.close(parent)
                parent = child
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or total + info.st_size > p["limit"]:
                    raise ValueError("invalid or oversized artifact")
                with os.fdopen(fd, "rb", closefd=False) as f:
                    data = f.read(p["limit"] - total + 1)
                total += len(data)
                if total > p["limit"]:
                    raise ValueError("oversized artifact")
                files.append({"name": path, "content": data.decode("utf-8")})
            finally:
                os.close(fd)
        finally:
            os.close(parent)
finally:
    os.close(root)
sys.stdout.write(json.dumps({"output": result.stdout.decode("utf-8"), "artifacts": files}))
"""


async def collect_text_artifacts(
    runner: Runner, request: RunnerRequest, paths: tuple[str, ...], limit: int
) -> tuple[str, str, list[dict[str, Any]]]:
    payload = json.dumps(
        {"command": request.command, "input": request.stdin.decode("utf-8"), "paths": paths, "limit": limit}
    )
    wrapped = replace(request, command=("python3", "-I", "-c", _COLLECTOR), stdin=payload.encode("utf-8"))
    handle = await runner.create(wrapped)
    try:
        result = await runner.execute(handle, wrapped)
    finally:
        await cleanup_or_defer(runner, handle)
    if result.exit_code:
        raise RunnerError("Sandbox command or artifact collection failed")
    try:
        envelope = json.loads(result.logs)
        output = envelope["output"]
        artifacts = envelope["artifacts"]
        if not isinstance(output, str) or not isinstance(artifacts, list):
            raise ValueError("invalid result")
        if [item["name"] for item in artifacts] != list(paths):
            raise ValueError("artifact names do not match")
        if any(not isinstance(item["content"], str) for item in artifacts):
            raise ValueError("invalid artifact content")
        if sum(len(item["content"].encode("utf-8")) for item in artifacts) > limit:
            raise ValueError("artifact limit exceeded")
    except (ValueError, TypeError, KeyError, UnicodeError) as exc:
        raise RunnerError("Invalid sandbox artifact result") from exc
    return output, result.stderr.decode("utf-8", errors="replace"), artifacts
