"""Shared parsing for structured LLM judge responses."""

import json


def parse_judge_json(content: str) -> dict:
    """Read a JSON object from a judge response, allowing surrounding prose."""
    start = content.find("{")
    end = content.rfind("}")
    if start < 0 or end < start:
        raise ValueError("The judge returned invalid JSON")
    try:
        result = json.loads(content[start : end + 1])
    except json.JSONDecodeError as exc:
        raise ValueError("The judge returned invalid JSON") from exc
    if not isinstance(result, dict):
        raise ValueError("The judge returned an invalid result")
    return result
