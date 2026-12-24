"""Confined artifact collection in a real local sandbox."""

import os
from uuid import uuid4

import pytest

from server.app.automation.runners.base import RunnerError, RunnerRequest
from server.app.automation.runners.file_artifacts import collect_text_artifacts
from server.app.automation.runners.local import PodmanRunner
from server.app.automation.schemas import ExecutionLimits, ExecutionProfileDefinition, TaskDefinition


@pytest.mark.unit
def test_artifact_paths_reject_traversal():
    values = {
        "kind": "task",
        "instruction_template": "run",
        "expected_output": "JSON",
        "input_schema": {"type": "object", "properties": {}},
        "output_schema": {"type": "object", "properties": {}},
        "execution_profile": {"definition_id": "aio_execution_profile_" + "a" * 32, "revision": 1},
        "sandbox_command": ["true"],
    }
    for path in ("../escape", "/absolute", "dir/../escape", "dir//file"):
        with pytest.raises(ValueError, match="relative"):
            TaskDefinition.model_validate({**values, "sandbox_artifacts": [path]})


@pytest.mark.integration
async def test_file_collection_rejects_symlink_escape():
    image = os.getenv("AIO_TEST_PYTHON_IMAGE")
    if not image:
        pytest.skip("Set AIO_TEST_PYTHON_IMAGE to a locally cached Python image")
    profile = ExecutionProfileDefinition(kind="execution_profile", image=image, runner="local")
    request = RunnerRequest(
        uuid4(),
        uuid4(),
        uuid4(),
        profile,
        ("python3", "-c", "import os; os.symlink('/etc/passwd','leak'); print('{}')"),
        b"{}",
    )
    with pytest.raises(RunnerError, match="artifact collection failed"):
        await collect_text_artifacts(PodmanRunner(ExecutionLimits()), request, ("leak",), 1024)
