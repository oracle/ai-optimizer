"""Decision parsing, outcome semantics and sanitized grading failures."""
# spell-checker: disable

import json
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp.tools.function_tool import FunctionTool
from litellm.exceptions import APIConnectionError
from pydantic import ValidationError

from server.app.core.mcp import mcp
from server.app.core.settings import settings
from server.app.mcp.tools import vs_grade
from server.app.models.grading import GradeOutcome, VectorGradeResponse, grade_error

_SPEC = MagicMock(name="LiteLlmModelSpec")


def _response(monkeypatch, value):
    invoke = AsyncMock(return_value=value)
    monkeypatch.setattr(vs_grade, "ainvoke_text_from_spec", invoke)
    return invoke


def _error(monkeypatch, error):
    invoke = AsyncMock(side_effect=error)
    monkeypatch.setattr(vs_grade, "ainvoke_text_from_spec", invoke)
    return invoke


def _enabled(configure_ll_model, prompt_config_factory):
    settings.client_settings.vector_search.grade = True
    configure_ll_model(provider="openai", model_id="gpt-grade")
    prompt_config_factory("optimizer_vs-grade", "Question: {question}\nDocs: {documents}")


@pytest.mark.parametrize(
    "reply, decision",
    [
        ("yes", "yes"),
        (" No \n", "no"),
        ("YES", "yes"),
        ("Yes.", "yes"),
        ("no!", "no"),
        ("yes?", "yes"),
        ('"yes"', "yes"),
        ("'NO'", "no"),
        ('"Yes."', "yes"),
        ("'no!'", "no"),
        ('"yes?"', "yes"),
        ("'no.'", "no"),
        ('"yes!"', "yes"),
        ("'no?'", "no"),
        ('"yes".', "yes"),
        ("'no'!", "no"),
        ('"yes"?', "yes"),
        ("'no'.", "no"),
        ('"yes"!', "yes"),
        ("'no'?", "no"),
        (' \t"YES."\n', "yes"),
    ],
)
async def test_bounded_binary_decisions(reply, decision, configure_ll_model, prompt_config_factory, monkeypatch):
    _enabled(configure_ll_model, prompt_config_factory)
    invoke = _response(monkeypatch, reply)
    result = await vs_grade._vs_grade_impl("Q", [{"page_content": "Doc"}])
    invoke.assert_awaited_once()
    assert result.status == "success"
    assert result.relevant == decision
    assert result.grading_performed is True
    assert result.error_code is None
    assert result.formatted_documents == ("Doc" if decision == "yes" else "")


@pytest.mark.parametrize(
    "reply",
    [
        "yesterday",
        "none",
        "not relevant",
        "yes or no",
        "no, yes",
        "Yes, because the passage answers the question",
        "The answer is no",
        "yes/no",
        "Yes..",
        "no!?",
        '"yes."!',
        "'no!'?",
        '"yes',
        'yes"',
        "'no",
        "no'",
        "\"yes'",
        "'no\"",
        '""yes""',
        '" yes "',
        "yes .",
        "yes,",
        "no:",
        "(yes)",
        "yeſ",
        '{"relevant":"yes"}',
        "```yes```",
        "",
        " ",
        "maybe",
        None,
        1,
    ],
)
async def test_malformed_reply_is_not_a_decision(
    reply,
    configure_ll_model,
    prompt_config_factory,
    monkeypatch,
    caplog,
):
    _enabled(configure_ll_model, prompt_config_factory)
    invoke = _response(monkeypatch, reply)
    result = await vs_grade._vs_grade_impl("private question", [{"page_content": "private passage"}])
    invoke.assert_awaited_once()
    assert result == grade_error("invalid_response", 1)
    assert result.relevant is None and result.grading_performed is False
    assert "private question" not in caplog.text and "private passage" not in caplog.text


@pytest.mark.parametrize(
    "error",
    [
        APIConnectionError("private service detail", "openai", "gpt-grade"),
        TimeoutError("private service detail"),
        RuntimeError("private service detail"),
    ],
)
async def test_service_failure_is_not_irrelevance(
    error,
    configure_ll_model,
    prompt_config_factory,
    monkeypatch,
    caplog,
):
    _enabled(configure_ll_model, prompt_config_factory)
    invoke = _error(monkeypatch, error)
    result = await vs_grade._vs_grade_impl("Q", [{"page_content": "Doc"}])
    invoke.assert_awaited_once()
    assert result == grade_error("service_error", 1)
    assert "private service detail" not in caplog.text
    assert "private service detail" not in result.model_dump_json()


async def test_disabled_is_an_explicit_bypass(monkeypatch):
    settings.client_settings.vector_search.grade = False

    async def unexpected(*args, **kwargs):
        raise AssertionError("No model invocation expected")

    monkeypatch.setattr(vs_grade, "_grade_documents_with_llm", unexpected)
    result = await vs_grade._vs_grade_impl("Q", [{"page_content": "Doc"}])
    assert result.status == "skipped" and result.skip_reason == "grading_disabled"
    assert result.relevant is None and result.grading_performed is False
    assert result.formatted_documents == "Doc"


@pytest.mark.parametrize("documents", [[], [{"page_content": "  "}]])
async def test_empty_documents_do_not_invoke_model(documents, monkeypatch):
    monkeypatch.setattr(vs_grade, "resolve_client", lambda *_: pytest.fail("No configuration needed"))
    result = await vs_grade._vs_grade_impl("Q", documents)
    assert result.status == "skipped" and result.skip_reason == "empty_documents"
    assert result.relevant is None and result.formatted_documents == ""


@pytest.mark.parametrize("documents", [[{}], [{"page_content": 3}], ["text"]])
async def test_malformed_records_return_input_error(documents):
    assert await vs_grade._vs_grade_impl("Q", documents) == grade_error("invalid_documents", len(documents))


async def test_missing_prompt(configure_ll_model, monkeypatch):
    settings.client_settings.vector_search.grade = True
    configure_ll_model(provider="openai", model_id="gpt-grade")
    monkeypatch.setattr(vs_grade, "find_prompt", lambda _: None)
    assert await vs_grade._vs_grade_impl("Q", [{"page_content": "Doc"}]) == grade_error("missing_prompt", 1)


async def test_invalid_prompt(configure_ll_model, prompt_config_factory):
    settings.client_settings.vector_search.grade = True
    configure_ll_model(provider="openai", model_id="gpt-grade")
    prompt_config_factory("optimizer_vs-grade", "Unknown {private_placeholder}")
    result = await vs_grade._vs_grade_impl("Q", [{"page_content": "Doc"}])
    assert result == grade_error("invalid_prompt", 1)


async def test_configuration_failure(prompt_config_factory, monkeypatch):
    settings.client_settings.vector_search.grade = True

    def fail(*args, **kwargs):
        raise RuntimeError("private configuration detail")

    monkeypatch.setattr(vs_grade.LiteLlmModelSpec, "from_ll_model_settings", fail)
    assert await vs_grade._vs_grade_impl("Q", [{"page_content": "Doc"}]) == grade_error("configuration_error", 1)


@pytest.mark.parametrize(
    "payload, expected_count",
    [
        ("{bad", 0),
        ("null", 0),
        ("1", 0),
        ("{}", 0),
        ('{"documents": {}}', 0),
        ('{"documents": [], "status": "error"}', 0),
        ([{"page_content": 1}], 1),
        ('[{"page_content": 1}]', 1),
        ('{"documents": [{"page_content": 1}]}', 1),
    ],
)
async def test_registered_tool_returns_structured_input_error(payload, expected_count):
    vs_grade.register_grade_tool()
    tool = cast(FunctionTool, await mcp.local_provider.get_tool("optimizer_vs_grade"))
    result = await tool.fn(thread_id="abc", question="Q", documents=payload)
    assert result == grade_error("invalid_documents", expected_count)


async def test_registered_tool_keeps_workspace_boundary(monkeypatch):
    settings.client_settings.vector_search.grade = False

    async def workspace(_):
        raise RuntimeError("private workspace detail")

    monkeypatch.setattr(vs_grade, "mcp_workspace_key", workspace)
    vs_grade.register_grade_tool()
    tool = cast(FunctionTool, await mcp.local_provider.get_tool("optimizer_vs_grade"))
    assert await tool.fn(thread_id="abc", question="Q", documents=[{"page_content": "Doc"}]) == grade_error(
        "configuration_error", 1
    )


async def test_registered_tool_accepts_retriever_envelope(monkeypatch):
    settings.client_settings.vector_search.grade = False

    async def workspace(_):
        return "CONFIGURED"

    monkeypatch.setattr(vs_grade, "mcp_workspace_key", workspace)
    vs_grade.register_grade_tool()
    tool = cast(FunctionTool, await mcp.local_provider.get_tool("optimizer_vs_grade"))
    result = await tool.fn(
        thread_id="abc",
        question="Q",
        documents=json.dumps({"status": "success", "documents": [{"page_content": "Doc"}]}),
    )
    assert result.skip_reason == "grading_disabled" and result.formatted_documents == "Doc"


@pytest.mark.parametrize(
    "values",
    [
        {"status": "success", "relevant": "yes", "grading_performed": False},
        {"status": "error", "relevant": "yes", "error_code": "service_error"},
        {"status": "skipped", "relevant": "no", "skip_reason": "empty_documents"},
    ],
)
def test_inconsistent_outcomes_are_rejected(values):
    with pytest.raises(ValidationError):
        GradeOutcome.model_validate(values)


def test_error_cannot_carry_passages():
    with pytest.raises(ValidationError):
        VectorGradeResponse(status="error", error_code="service_error", formatted_documents="Doc", num_documents=1)
