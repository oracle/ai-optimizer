"""Behavioral coverage for task evaluation metrics."""

from unittest.mock import AsyncMock

import pytest

from server.app.automation import evaluations


@pytest.mark.unit
async def test_evaluation_metrics_report_independent_errors(monkeypatch):
    monkeypatch.setattr(
        evaluations,
        "_invoke_model",
        AsyncMock(return_value=('{"correctness":true,"correctness_reason":"matches"}', {"total_tokens": 20})),
    )
    results = await evaluations.evaluate(
        [
            {"type": "exact", "expected_field": "expected", "actual_field": "answer"},
            {"type": "regex", "actual_field": "answer", "pattern": "^yes$"},
            {"type": "json_schema", "schema": {"type": "object", "required": ["answer"]}},
            {
                "type": "llm_correctness",
                "prompt_template": "Assess correctness",
                "resolved_model": {"provider": "openai", "id": "judge"},
            },
            {"type": "exact", "expected_field": "missing", "actual_field": "answer"},
        ],
        {"expected": "yes"},
        {"answer": "yes"},
    )
    assert [item["status"] for item in results] == ["SUCCEEDED"] * 4 + ["ERROR"]
    assert all(item["passed"] for item in results[:4])
    assert results[3]["usage"] == {"total_tokens": 20}
