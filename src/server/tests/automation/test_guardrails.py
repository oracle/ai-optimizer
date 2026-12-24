"""Behavioral tests for task guardrail decisions."""

import pytest

from server.app.automation.guardrails import evaluate_guardrails


@pytest.mark.parametrize(
    ("mode", "configuration", "value", "passed"),
    [
        ("required_fields", {"fields": ["answer"]}, {"answer": "yes"}, True),
        ("required_fields", {"fields": ["answer"]}, {}, False),
        ("numeric", {"field": "score", "minimum": 0.5}, {"score": 0.2}, False),
        ("numeric", {"field": "score", "minimum": 0.5}, {"score": 0.8}, True),
        ("regex", {"pattern": "yes", "flags": ["IGNORECASE"]}, {"answer": "YES"}, True),
        ("json_schema", {"schema": {"type": "object", "required": ["answer"]}}, {}, False),
    ],
)
def test_guardrail_decisions(mode, configuration, value, passed):
    binding = {"placement": "output", "spec": {"mode": mode, "configuration": configuration}}
    assert evaluate_guardrails([binding], "input", value) == []
    assert evaluate_guardrails([binding], "output", value)[0]["passed"] is passed
