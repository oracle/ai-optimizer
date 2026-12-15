"""
Copyright (c) 2024, 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.

Tests for testbed generation utilities.
"""
# spell-checker:disable

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from server.app.testbed.generation import (
    _parse_qa_jsonl,
    _select_diverse_chunks,
    generate_qa_records,
    jsonl_to_json_content,
)

# ---------------------------------------------------------------------------
# jsonl_to_json_content
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_jsonl_single_json_object():
    """Single JSON object passes through."""
    result = jsonl_to_json_content('{"question": "What?", "answer": "Yes."}')
    assert '"question"' in result
    assert '"answer"' in result


@pytest.mark.unit
def test_jsonl_json_array():
    """JSON array passes through."""
    result = jsonl_to_json_content('[{"q": "a"}, {"q": "b"}]')
    assert result.startswith("[")


@pytest.mark.unit
def test_jsonl_multi_line():
    """JSONL (newline-delimited) is converted to a JSON array."""
    content = '{"q": "a"}\n{"q": "b"}'
    result = jsonl_to_json_content(content)
    assert result.startswith("[")


@pytest.mark.unit
def test_jsonl_single_line_jsonl():
    """Single-line JSONL returns the object directly (not wrapped in array)."""
    result = jsonl_to_json_content('{"q": "a"}')
    assert result.startswith("{")


@pytest.mark.unit
def test_jsonl_bytes_input():
    """Bytes input is decoded to UTF-8 before parsing."""
    result = jsonl_to_json_content(b'{"q": "a"}')
    assert '"q"' in result


@pytest.mark.unit
def test_jsonl_invalid_content():
    """Invalid content raises ValueError."""
    with pytest.raises(ValueError, match="Invalid JSONL"):
        jsonl_to_json_content("not json at all\nalso not json")


# ---------------------------------------------------------------------------
# Generation helpers
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_select_diverse_chunks_chooses_distant_vectors():
    """Farthest-first selection covers semantically different passages."""
    chunks = ["A", "near A", "B"]
    embeddings = [[1.0, 0.0], [0.99, 0.01], [0.0, 1.0]]

    selected = _select_diverse_chunks(chunks, embeddings, 2)

    assert selected == [0, 2]


@pytest.mark.unit
def test_select_diverse_chunks_caps_to_available_passages():
    """Question slots can cycle over a passage set smaller than the request."""
    selected = _select_diverse_chunks(["A", "B"], [[1.0, 0.0], [0.0, 1.0]], 5)
    assert selected == [0, 1]


@pytest.mark.unit
def test_parse_qa_jsonl_allows_fenced_independent_records():
    """JSONL parsing accepts complete objects and ignores markdown fences."""
    assert _parse_qa_jsonl('```json\n{"index": 1}\n{"index": 2}\n```') == [{"index": 1}, {"index": 2}]


@pytest.mark.unit
def test_parse_qa_jsonl_discards_malformed_lines():
    """One malformed object does not invalidate independently framed records."""
    assert _parse_qa_jsonl('{"index": 1}\n{"index" 2}\n{"index": 3}') == [{"index": 1}, {"index": 3}]


@pytest.mark.unit
async def test_generate_qa_records_discards_only_invalid_jsonl_records():
    """Valid independent records survive one malformed record without another model call."""
    embedding_client = MagicMock()
    embedding_client.aembed_documents = AsyncMock(return_value=[[1.0, 0.0], [0.0, 1.0], [-1.0, 0.0]])
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content=(
                        '{"index": 0, "question": "Capital?", "reference_answer": "Paris", '
                        '"topic": "France", "question_type": "simple"}\n'
                        '{"index": 1, "question": "Broken" "reference_answer": "Missing comma"}\n'
                        '{"index": 2, "question": "Language?", "reference_answer": "French", '
                        '"topic": "France", "question_type": "simple"}'
                    )
                )
            )
        ]
    )

    with (
        patch("server.app.testbed.generation._embedding_client", return_value=embedding_client),
        patch(
            "server.app.testbed.generation.litellm.acompletion", new_callable=AsyncMock, return_value=response
        ) as call,
    ):
        records = await generate_qa_records(
            [
                SimpleNamespace(text="The capital of France is Paris."),
                SimpleNamespace(text="Paris is in France."),
                SimpleNamespace(text="A primary language of France is French."),
            ],
            3,
            {"model": "provider/model"},
            {"model": "provider/embed"},
        )

    call.assert_awaited_once()
    assert call.await_args is not None
    assert call.await_args.kwargs["temperature"] == 0
    assert [record["question"] for record in records] == ["Capital?", "Language?"]
