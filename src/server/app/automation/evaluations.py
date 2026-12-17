"""Evaluation of completed task output."""

import json
import re

from jsonschema import Draft202012Validator

from server.app.automation.telemetry import operation
from server.app.models.judge import parse_judge_json

from .execution import _invoke_model
from .schemas import ModelBinding


@operation("evaluation.execute")
async def evaluate(metrics: list[dict], task_input: dict, output: dict) -> list[dict]:
    results = []
    for metric in metrics:
        kind = metric["type"]
        try:
            if kind == "exact":
                expected = task_input[metric["expected_field"]]
                actual = output[metric["actual_field"]]
                result = {"passed": actual == expected}
            elif kind == "regex":
                actual = output[metric["actual_field"]]
                result = {"passed": re.search(metric["pattern"], str(actual)) is not None}
            elif kind == "json_schema":
                errors = list(Draft202012Validator(metric["schema"]).iter_errors(output))
                result = {"passed": not errors, "message": errors[0].message if errors else "Valid"}
            elif kind == "llm_correctness":
                prompt = (
                    metric["prompt_template"]
                    + "\n\nInput: "
                    + json.dumps(task_input, ensure_ascii=False)
                    + "\nOutput: "
                    + json.dumps(output, ensure_ascii=False)
                    + '\nReturn JSON with boolean "correctness" and string "correctness_reason".'
                )
                response, usage = await _invoke_model(ModelBinding.model_validate(metric["resolved_model"]), prompt)
                parsed = parse_judge_json(response)
                if not isinstance(parsed.get("correctness"), bool):
                    raise ValueError("Judge result requires boolean correctness")
                result = {
                    "passed": parsed["correctness"],
                    "message": str(parsed.get("correctness_reason", ""))[:2000],
                    "usage": usage,
                }
            else:
                raise ValueError("Unsupported metric")
            results.append({"type": kind, "status": "SUCCEEDED", **result})
        except Exception:
            results.append({"type": kind, "status": "ERROR", "message": "Evaluation failed"})
    return results
