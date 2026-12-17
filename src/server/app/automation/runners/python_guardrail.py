"""Execute Python guardrails exclusively inside a configured sandbox."""

import json
from dataclasses import replace
from typing import Any

from .base import Runner, RunnerError, RunnerRequest, cleanup_or_defer

_BOOTSTRAP = r"""
import json, sys
payload = json.load(sys.stdin)
namespace = {}
exec(compile(payload["code"], "<guardrail>", "exec"), namespace)
result = namespace["check"](payload["input"])
sys.stdout.write(json.dumps(result, separators=(",", ":")))
"""


async def run_python_guardrail(
    runner: Runner, request: RunnerRequest, code: str, value: dict[str, Any]
) -> dict[str, Any]:
    """Run a snippet defining check(input), returning a strict JSON decision."""
    payload = json.dumps({"code": code, "input": value}, ensure_ascii=False).encode("utf-8")
    request = replace(request, command=("python3", "-I", "-c", _BOOTSTRAP), stdin=payload)
    handle = await runner.create(request)
    try:
        result = await runner.execute(handle, request)
    finally:
        await cleanup_or_defer(runner, handle)
    if result.exit_code != 0:
        raise RunnerError("Python guardrail did not complete successfully")
    try:
        decision = json.loads(result.logs)
    except (ValueError, UnicodeDecodeError) as exc:
        raise RunnerError("Python guardrail did not return a JSON decision") from exc
    if (
        not isinstance(decision, dict)
        or set(decision) - {"passed", "message"}
        or type(decision.get("passed")) is not bool
        or not isinstance(decision.get("message", ""), str)
        or len(decision.get("message", "")) > 2000
    ):
        raise RunnerError("Python guardrail returned an invalid decision")
    return {"passed": decision["passed"], "message": decision.get("message", "")}
