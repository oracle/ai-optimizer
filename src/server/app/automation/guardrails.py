"""Deterministic task guardrail evaluation."""

import json
import re
from typing import Any

from jsonschema import Draft202012Validator


def evaluate_guardrails(bindings: list[dict], placement: str, value: dict[str, Any]) -> list[dict]:
    results = []
    for binding in bindings:
        if binding["placement"] != placement:
            continue
        spec = binding["spec"]
        config = spec["configuration"]
        mode = spec["mode"]
        if mode == "json_schema":
            errors = list(Draft202012Validator(config["schema"]).iter_errors(value))
            passed = not errors
            message = errors[0].message if errors else "Valid"
        elif mode == "required_fields":
            missing = [field for field in config["fields"] if field not in value]
            passed = not missing
            message = "Missing fields: " + ", ".join(missing) if missing else "Valid"
        elif mode == "numeric":
            number = value.get(config["field"])
            passed = (
                isinstance(number, (int, float))
                and not isinstance(number, bool)
                and (config.get("minimum") is None or number >= config["minimum"])
                and (config.get("maximum") is None or number <= config["maximum"])
            )
            message = "Valid" if passed else "Value is missing, non-numeric, or outside the configured range"
        elif mode == "regex":
            flags = 0
            for flag in config.get("flags", []):
                flags |= getattr(re, flag)
            passed = re.search(config["pattern"], json.dumps(value, ensure_ascii=False), flags) is not None
            message = "Valid" if passed else "Pattern did not match"
        else:
            raise ValueError(f"Unsupported guardrail mode: {mode}")
        results.append({**binding, "passed": passed, "message": message})
    return results
