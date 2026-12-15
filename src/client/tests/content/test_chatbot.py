"""
Copyright (c) 2024, 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.

Unit tests for client.app.content.chatbot (functions only — not module-level page code)
"""
# spell-checker: disable

import sys
from inspect import unwrap
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from client.tests.conftest import AttrDict, make_http_error

MODULE = "client.app.content.chatbot"
MEMORY_MODULE = "client.app.content.memory"
HELPERS = "client.app.core.helpers"
SIDEBAR = "client.app.core.sidebar"

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _make_state(extra=None):
    data = AttrDict(
        {
            "settings": {
                "database_configs": [],
                "model_configs": [],
                "client_settings": {},
            },
            "optimizer_client": "test-client",
        }
    )
    if extra:
        data.update(extra)
    return data


# ---------------------------------------------------------------------------
# Module import helper — chatbot.py has module-level sidebar/st calls
# ---------------------------------------------------------------------------
def _ensure_chatbot_loaded():
    """Import chatbot module once with module-level code neutralized.

    chatbot.py has module-level calls (sidebar, st.chat_input, etc.) and
    references ``state`` (streamlit session_state via ``from streamlit
    import session_state as state``). We must mock the entire ``streamlit``
    module so the ``from streamlit import session_state`` binding picks up
    our mock state.
    """
    if "client.app.content.chatbot" in sys.modules:
        return

    import streamlit as real_st

    state = _make_state()
    # Patch streamlit.session_state so `from streamlit import session_state as state` works
    with (
        patch.object(real_st, "session_state", state),
        patch(f"{SIDEBAR}.toolkit_sidebar"),
        patch(f"{SIDEBAR}.history_sidebar"),
        patch(f"{SIDEBAR}.lm_sidebar", return_value=[]),
        patch(f"{SIDEBAR}.vector_search_sidebar"),
        patch(f"{SIDEBAR}.state", state),
        patch(f"{HELPERS}.state", state),
        patch(
            "client.app.core.api.api_get",
            side_effect=lambda path, **_kwargs: (
                []
                if path in {"chat/conversations", "chat/memory-stores"}
                else {"messages": [], "thread_id": "thread", "memory_store_id": "AIO_MEMORY_DEF"}
            ),
        ),
    ):
        import client.app.content.chatbot  # noqa: F401


_ensure_chatbot_loaded()


class TestStartConversation:
    """Tests for _start_conversation."""

    def test_calls_api_patch(self):
        """Verify API patch is called to clear server history."""
        state = _make_state()
        with (
            patch(f"{MODULE}.state", state),
            patch(f"{MODULE}.api_patch") as mock_patch,
        ):
            from client.app.content.chatbot import _start_conversation

            _start_conversation(persist=True)
        mock_patch.assert_called_once()

    def test_failed_rotation_preserves_private_conversation(self, mock_st):
        """Preserve the active mode when Server rotation fails."""
        state = _make_state()
        state["persist_chat"] = False
        with (
            patch(f"{MODULE}.state", state),
            patch(f"{MODULE}.st", mock_st),
            patch(f"{MODULE}.api_patch", side_effect=httpx.ConnectError("fail")),
        ):
            from client.app.content.chatbot import _start_conversation

            _start_conversation(persist=True)
        assert state["persist_chat"] is False
        mock_st.toast.assert_called_once()

    def test_private_conversation_starts_without_server_rotation(self):
        state = _make_state()
        state["private_chat_messages"] = [{"role": "user", "content": "prior turn"}]
        with patch(f"{MODULE}.state", state), patch(f"{MODULE}.api_patch") as api_patch:
            from client.app.content.chatbot import _start_conversation

            _start_conversation(persist=False)

        api_patch.assert_not_called()
        assert state["persist_chat"] is False
        assert "private_chat_messages" not in state


@pytest.mark.parametrize(
    "persist,thread_id,created_at,expected_label",
    [
        (True, "current", None, "Untitled conversation"),
        (True, "current", "2026-12-09T14:30:00Z", "Conversation from 09 Dec 2026 14:30"),
        (False, None, None, "Incognito"),
    ],
)
def test_conversation_controls(mock_st, persist, thread_id, created_at, expected_label):
    from client.app.content.chatbot import _conversation_controls

    row = mock_st.container.return_value
    row.button.return_value = False
    conversations = [
        {"thread_id": "current", "title": None, "created_at": created_at},
        {"thread_id": "earlier", "title": "Earlier chat", "created_at": None},
    ]
    with (
        patch(f"{MODULE}.st", mock_st),
        patch(f"{MODULE}.state", _make_state()),
        patch(f"{MODULE}.api_get", return_value=conversations),
    ):
        _conversation_controls(persist, thread_id)

    assert row.selectbox.call_args.args == ("Conversation", ["current", "earlier"])
    assert row.selectbox.call_args.kwargs["format_func"]("earlier") == "Earlier chat"
    assert row.selectbox.call_args.kwargs["placeholder"] == expected_label
    if thread_id:
        assert row.selectbox.call_args.kwargs["format_func"](thread_id) == expected_label
    assert row.button.call_args_list[0].args == ("New",)
    assert row.button.call_args_list[0].kwargs == {"type": "primary"}
    assert row.button.call_args_list[1].args == ("Rename",)
    assert row.button.call_args_list[1].kwargs == {"disabled": not persist}
    assert row.button.call_args_list[2].args == ("Delete",)
    assert row.button.call_args_list[2].kwargs == {"disabled": not persist}


def test_rename_opens_modal_for_saved_conversation(mock_st):
    from client.app.content.chatbot import _conversation_controls

    mock_st.container.return_value.button.side_effect = [False, True, False]
    conversations = [{"thread_id": "current", "title": "Current chat", "created_at": None}]
    with (
        patch(f"{MODULE}.st", mock_st),
        patch(f"{MODULE}.state", _make_state()),
        patch(f"{MODULE}.api_get", return_value=conversations),
        patch(f"{MODULE}._rename_conversation") as dialog,
    ):
        _conversation_controls(True, "current")

    dialog.assert_called_once_with("current", "Current chat", "AIO_MEMORY_DEF")


# ---------------------------------------------------------------------------
# _extract_search_query
# ---------------------------------------------------------------------------
def _rephrase_payload(rephrased: str = "What is data redaction?") -> str:
    import json

    return json.dumps(
        {
            "original_prompt": "data redaction?",
            "rephrased_prompt": rephrased,
            "was_rephrased": True,
            "status": "success",
        }
    )


def _content_blocks(text: str) -> str:
    import json

    return json.dumps([{"type": "text", "text": text, "id": "lc_abc123"}])


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("data redaction?", "data redaction?"),
        (_content_blocks(_rephrase_payload()), "What is data redaction?"),
        (_rephrase_payload(), "What is data redaction?"),
        (_content_blocks("simple query"), "simple query"),
        ("not json {", "not json {"),
    ],
    ids=[
        "plain_string",
        "content_blocks_with_rephrase",
        "rephrase_without_content_blocks",
        "content_blocks_plain",
        "malformed_json",
    ],
)
def test_extract_search_query(raw, expected):
    """_extract_search_query unwraps LangChain content blocks and RephrasePrompt JSON."""
    from client.app.content.chatbot import _extract_search_query

    assert _extract_search_query(raw) == expected


# ---------------------------------------------------------------------------
# show_vector_search_refs
# ---------------------------------------------------------------------------
class TestShowVectorSearchRefs:
    """Tests for show_vector_search_refs."""

    def test_renders_refs(self, mock_st):
        """Renders markdown references header for provided docs."""
        vs_meta = {
            "documents": [
                {
                    "page_content": "text1",
                    "metadata": {"similarity_score": 0.95, "source": "doc1", "filename": "f1.pdf"},
                },
                {"page_content": "text2", "metadata": {"similarity_score": 0.80}},
            ],
        }
        with patch(f"{MODULE}.st", mock_st):
            from client.app.content.chatbot import show_vector_search_refs

            show_vector_search_refs(vs_meta)
        mock_st.markdown.assert_any_call("**References:**")

    def test_score_in_label(self, mock_st):
        """Similarity score appears in the popover label."""
        vs_meta = {"documents": [{"page_content": "text", "metadata": {"similarity_score": 0.95}}]}
        col = MagicMock()
        popover_ctx = MagicMock()
        popover_ctx.__enter__ = MagicMock()
        popover_ctx.__exit__ = MagicMock(return_value=False)
        col.popover.return_value = popover_ctx
        mock_st.columns.side_effect = None
        mock_st.columns.return_value = [col, MagicMock(), MagicMock()]
        with patch(f"{MODULE}.st", mock_st):
            from client.app.content.chatbot import show_vector_search_refs

            show_vector_search_refs(vs_meta)
        label = col.popover.call_args[0][0]
        assert "0.95" in label

    def test_no_score(self, mock_st):
        """Missing similarity score produces a plain reference label."""
        vs_meta = {"documents": [{"page_content": "text", "metadata": {}}]}
        col = MagicMock()
        popover_ctx = MagicMock()
        popover_ctx.__enter__ = MagicMock()
        popover_ctx.__exit__ = MagicMock(return_value=False)
        col.popover.return_value = popover_ctx
        mock_st.columns.side_effect = None
        mock_st.columns.return_value = [col, MagicMock(), MagicMock()]
        with patch(f"{MODULE}.st", mock_st):
            from client.app.content.chatbot import show_vector_search_refs

            show_vector_search_refs(vs_meta)
        label = col.popover.call_args[0][0]
        assert "Reference:" in label

    def test_metadata_expander_with_vs_metadata(self, mock_st):
        """Expander is rendered when vs_metadata is provided."""
        vs_meta = {
            "documents": [{"page_content": "text", "metadata": {"filename": "f1.pdf"}}],
            "searched_tables": ["t1"],
            "context_input": "query",
        }
        col = MagicMock()
        popover_ctx = MagicMock()
        popover_ctx.__enter__ = MagicMock()
        popover_ctx.__exit__ = MagicMock(return_value=False)
        col.popover.return_value = popover_ctx
        mock_st.columns.side_effect = None
        mock_st.columns.return_value = [col, MagicMock(), MagicMock()]
        with patch(f"{MODULE}.st", mock_st):
            from client.app.content.chatbot import show_vector_search_refs

            show_vector_search_refs(vs_meta)
        mock_st.expander.assert_called_once()

    def test_source_docs_in_expander(self, mock_st):
        """Source documents trigger an expander widget."""
        vs_meta = {"documents": [{"page_content": "text", "metadata": {"filename": "file.pdf"}}]}
        col = MagicMock()
        popover_ctx = MagicMock()
        popover_ctx.__enter__ = MagicMock()
        popover_ctx.__exit__ = MagicMock(return_value=False)
        col.popover.return_value = popover_ctx
        mock_st.columns.side_effect = None
        mock_st.columns.return_value = [col, MagicMock(), MagicMock()]
        with patch(f"{MODULE}.st", mock_st):
            from client.app.content.chatbot import show_vector_search_refs

            show_vector_search_refs(vs_meta)
        mock_st.expander.assert_called_once()

    def test_missing_page_content_filtered(self, mock_st):
        """Documents without page_content are silently skipped; expander still renders."""
        vs_meta = {
            "documents": [
                {"metadata": {"similarity_score": 0.5}},
                {"page_content": "", "metadata": {}},
                {"page_content": None, "metadata": {}},
            ],
            "searched_tables": ["t1"],
            "context_input": "query",
        }
        with patch(f"{MODULE}.st", mock_st):
            from client.app.content.chatbot import show_vector_search_refs

            show_vector_search_refs(vs_meta)
        # No References header or columns because all documents were filtered out
        for call in mock_st.markdown.call_args_list:
            assert call[0][0] != "**References:**"
        mock_st.columns.assert_not_called()
        # Expander still renders
        mock_st.expander.assert_called_once()

    def test_empty_docs(self, mock_st):
        """Empty doc list still renders the expander with search details."""
        vs_meta = {"documents": [], "searched_tables": ["t1"], "context_input": "query"}
        with patch(f"{MODULE}.st", mock_st):
            from client.app.content.chatbot import show_vector_search_refs

            show_vector_search_refs(vs_meta)
        mock_st.expander.assert_called_once()


# ---------------------------------------------------------------------------
# _stream_chat (async generator)
# ---------------------------------------------------------------------------
class TestStreamChat:
    """Tests for _stream_chat."""

    def _setup_async_client(self, chunks):
        """Create properly nested async context manager mocks for httpx.AsyncClient + stream."""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()

        async def _aiter_text():
            for chunk in chunks:
                yield chunk

        mock_resp.aiter_text = _aiter_text

        # Inner async context manager: client.stream(...)
        stream_ctx = MagicMock()
        stream_ctx.__aenter__ = AsyncMock(return_value=mock_resp)
        stream_ctx.__aexit__ = AsyncMock(return_value=False)

        mock_client_instance = MagicMock()
        mock_client_instance.stream = MagicMock(return_value=stream_ctx)

        # Outer async context manager: httpx.AsyncClient(...)
        client_ctx = MagicMock()
        client_ctx.__aenter__ = AsyncMock(return_value=mock_client_instance)
        client_ctx.__aexit__ = AsyncMock(return_value=False)

        return client_ctx

    async def test_http_error_retains_response_detail(self):
        """A failed chat stream exposes its JSON detail after the stream closes."""
        from client.app.content.chatbot import _stream_chat
        from client.app.core.helpers import format_error

        detail = "AuthenticationError: Incorrect API key provided: sk-proj-****AQEA."
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _request: httpx.Response(502, json={"detail": detail}))
        )
        with (
            patch(f"{MODULE}.httpx.AsyncClient", return_value=client),
            patch(f"{MODULE}._base_url", return_value="http://test/v1"),
            patch(f"{MODULE}._headers", return_value={}),
            patch(f"{MODULE}.state", _make_state()),
            pytest.raises(httpx.HTTPStatusError) as caught,
        ):
            async for _ in _stream_chat({"messages": [{"role": "user", "content": "Hello"}]}, {}):
                pass

        assert format_error(caught.value) == "**AuthenticationError**\n\nIncorrect API key provided"

    async def test_yields_chunks(self):
        """Stream chunks are yielded as text content."""
        state = _make_state()
        chunks = [
            'data: {"type": "stream", "content": "Hello"}\n\n',
            'data: {"type": "stream", "content": " world"}\n\n',
            "data: [DONE]\n\n",
        ]
        client_ctx = self._setup_async_client(chunks)

        with (
            patch(f"{MODULE}.state", state),
            patch(f"{MODULE}._base_url", return_value="http://test/v1"),
            patch(f"{MODULE}._headers", return_value={"Authorization": "Bearer k"}),
            patch(f"{MODULE}.httpx.AsyncClient", return_value=client_ctx),
        ):
            from client.app.content.chatbot import _stream_chat

            metadata: dict = {}
            result = []
            async for chunk in _stream_chat({"messages": [{"role": "user", "content": "hi"}]}, metadata):
                result.append(chunk)
        assert result == ["Hello", " world"]

    async def test_local_https_disables_certificate_verification(self):
        """Local self-signed HTTPS streams should not verify the generated cert."""
        state = _make_state()
        chunks = ["data: [DONE]\n\n"]
        client_ctx = self._setup_async_client(chunks)

        with (
            patch(f"{MODULE}.state", state),
            patch(f"{MODULE}._base_url", return_value="https://127.0.0.1:8000/v1"),
            patch(f"{MODULE}._headers", return_value={"Authorization": "Bearer k"}),
            patch(f"{MODULE}.httpx.AsyncClient", return_value=client_ctx) as mock_client,
        ):
            from client.app.content.chatbot import _stream_chat

            async for _ in _stream_chat({"messages": [{"role": "user", "content": "hi"}]}, {}):
                pass

        mock_client.assert_called_once_with(timeout=120, verify=False)

    async def test_populates_token_usage(self):
        """Completion event populates token usage in metadata."""
        state = _make_state()
        chunks = [
            (
                'data: {"type": "completion", "content": "answer", "token_usage":'
                ' {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30}}\n\n'
            ),
            "data: [DONE]\n\n",
        ]
        client_ctx = self._setup_async_client(chunks)

        with (
            patch(f"{MODULE}.state", state),
            patch(f"{MODULE}._base_url", return_value="http://test/v1"),
            patch(f"{MODULE}._headers", return_value={}),
            patch(f"{MODULE}.httpx.AsyncClient", return_value=client_ctx),
        ):
            from client.app.content.chatbot import _stream_chat

            metadata: dict = {}
            async for _ in _stream_chat({"messages": []}, metadata):
                pass
        assert metadata["token_usage"]["total_tokens"] == 30

    async def test_populates_vs_metadata(self):
        """Completion event with vs_metadata populates metadata dict."""
        state = _make_state()
        chunks = [
            (
                'data: {"type": "completion", "content": "answer", '
                '"vs_metadata": {"documents": [{"page_content": "x"}]}}\n\n'
            ),
            "data: [DONE]\n\n",
        ]
        client_ctx = self._setup_async_client(chunks)

        with (
            patch(f"{MODULE}.state", state),
            patch(f"{MODULE}._base_url", return_value="http://test/v1"),
            patch(f"{MODULE}._headers", return_value={}),
            patch(f"{MODULE}.httpx.AsyncClient", return_value=client_ctx),
        ):
            from client.app.content.chatbot import _stream_chat

            metadata: dict = {}
            async for _ in _stream_chat({"messages": []}, metadata):
                pass
        assert "vs_metadata" in metadata

    async def test_populates_sql_metadata(self):
        """Completion event with sql_metadata populates metadata dict."""
        state = _make_state()
        chunks = [
            (
                'data: {"type": "completion", "content": "answer", '
                '"sql_metadata": {"executed_sql": ["SELECT * FROM drivers"]}}\n\n'
            ),
            "data: [DONE]\n\n",
        ]
        client_ctx = self._setup_async_client(chunks)

        with (
            patch(f"{MODULE}.state", state),
            patch(f"{MODULE}._base_url", return_value="http://test/v1"),
            patch(f"{MODULE}._headers", return_value={}),
            patch(f"{MODULE}.httpx.AsyncClient", return_value=client_ctx),
        ):
            from client.app.content.chatbot import _stream_chat

            metadata: dict = {}
            async for _ in _stream_chat({"messages": []}, metadata):
                pass
        assert metadata["sql_metadata"]["executed_sql"] == ["SELECT * FROM drivers"]

    async def test_populates_memory_degradation_metadata(self):
        state = _make_state()
        chunks = [
            (
                'data: {"type": "completion", "content": "answer", "complete": true, '
                '"memory_degraded": true, "memory_failure": "retrieval"}\n\n'
            ),
            "data: [DONE]\n\n",
        ]
        client_ctx = self._setup_async_client(chunks)

        with (
            patch(f"{MODULE}.state", state),
            patch(f"{MODULE}._base_url", return_value="http://test/v1"),
            patch(f"{MODULE}._headers", return_value={}),
            patch(f"{MODULE}.httpx.AsyncClient", return_value=client_ctx),
        ):
            from client.app.content.chatbot import _stream_chat

            metadata: dict = {}
            async for _ in _stream_chat({"messages": []}, metadata):
                pass

        assert metadata["memory_degraded"] is True
        assert metadata["memory_failure"] == "retrieval"

    async def test_error_type_raises(self):
        """Error-type SSE event raises RuntimeError."""
        state = _make_state()
        chunks = [
            'data: {"type": "error", "content": "Something failed"}\n\n',
        ]
        client_ctx = self._setup_async_client(chunks)

        with (
            patch(f"{MODULE}.state", state),
            patch(f"{MODULE}._base_url", return_value="http://test/v1"),
            patch(f"{MODULE}._headers", return_value={}),
            patch(f"{MODULE}.httpx.AsyncClient", return_value=client_ctx),
        ):
            from client.app.content.chatbot import _stream_chat

            with pytest.raises(RuntimeError, match="Something failed"):
                async for _ in _stream_chat({"messages": []}, {}):
                    pass

    async def test_malformed_json_skipped(self):
        """Malformed JSON lines are silently skipped."""
        state = _make_state()
        chunks = [
            "data: not-json\n\n",
            'data: {"type": "stream", "content": "ok"}\n\n',
            "data: [DONE]\n\n",
        ]
        client_ctx = self._setup_async_client(chunks)

        with (
            patch(f"{MODULE}.state", state),
            patch(f"{MODULE}._base_url", return_value="http://test/v1"),
            patch(f"{MODULE}._headers", return_value={}),
            patch(f"{MODULE}.httpx.AsyncClient", return_value=client_ctx),
        ):
            from client.app.content.chatbot import _stream_chat

            result = []
            async for chunk in _stream_chat({"messages": []}, {}):
                result.append(chunk)
        assert result == ["ok"]


# ---------------------------------------------------------------------------
# _handle_chat
# ---------------------------------------------------------------------------
def test_chat_resource_cache_reuses_and_invalidates_values():
    from client.app.content.chatbot import _cached_chat_resource, _invalidate_chat_resources

    state = _make_state()
    loader = MagicMock(return_value=[{"memory_store_id": "AIO_MEMORY_DEF"}])
    with patch(f"{MODULE}.state", state), patch(f"{MODULE}.time.monotonic", side_effect=[10.0, 11.0, 12.0]):
        first = _cached_chat_resource("_chat_cache_memory_stores", loader)
        second = _cached_chat_resource("_chat_cache_memory_stores", loader)
        _invalidate_chat_resources("memory_stores")
        third = _cached_chat_resource("_chat_cache_memory_stores", loader)

    assert first is second
    assert third == first
    assert loader.call_count == 2


def test_memory_store_cache_is_reused_between_reruns():
    from client.app.content.memory import load_memory_stores

    state = _make_state()
    stores = [{"memory_store_id": "AIO_MEMORY_DEF"}]
    with (
        patch(f"{MEMORY_MODULE}.state", state),
        patch(f"{MEMORY_MODULE}.api_get", return_value=stores) as api_get,
        patch(f"{MEMORY_MODULE}.time.monotonic", side_effect=[10.0, 11.0]),
    ):
        assert load_memory_stores() is stores
        assert load_memory_stores() is stores

    api_get.assert_called_once_with("chat/memory-stores")


def test_stream_rendering_is_rate_limited():
    from client.app.content.chatbot import _render_stream_chunk

    placeholder = MagicMock()
    chunks = []
    with patch(f"{MODULE}.time.monotonic", side_effect=[10.0, 10.01, 10.06]):
        rendered_at = _render_stream_chunk(placeholder, chunks, "one", None)
        rendered_at = _render_stream_chunk(placeholder, chunks, " two", rendered_at)
        _render_stream_chunk(placeholder, chunks, " three", rendered_at)

    assert [call.args[0] for call in placeholder.markdown.call_args_list] == ["one", "one two three"]


class TestHandleChat:
    """Tests for _handle_chat."""

    async def test_streams_to_placeholder(self, mock_st):
        """Streamed chunks are concatenated into assistant message."""
        state = _make_state()

        async def _mock_stream(_messages, _metadata):
            yield "Hello"
            yield " world"
            _metadata.update(answer="Hello world", persisted=True)

        with (
            patch(f"{MODULE}.st", mock_st),
            patch(f"{MODULE}.state", state),
            patch(f"{MODULE}._stream_chat", side_effect=_mock_stream),
        ):
            from client.app.content.chatbot import _handle_chat

            await _handle_chat("test input", persist=True, thread_id=None)
        # Streamed chunks are rendered via placeholder.markdown
        placeholder = mock_st.empty.return_value
        placeholder.markdown.assert_called_with("Hello world")

    async def test_incognito_request_can_use_selected_memory_store(self, mock_st):
        state = _make_state()
        request_body = None

        async def _mock_stream(body, metadata):
            nonlocal request_body
            request_body = body
            metadata.update(answer="FINANCE_DEMO", complete=True, persisted=False)
            yield "FINANCE_DEMO"

        with (
            patch(f"{MODULE}.st", mock_st),
            patch(f"{MODULE}.state", state),
            patch(f"{MODULE}._stream_chat", side_effect=_mock_stream),
        ):
            from client.app.content.chatbot import _handle_chat

            await _handle_chat(
                "preferred test database",
                persist=False,
                thread_id=None,
                memory_store_id="AIO_MEMORY_VEC",
                use_memories=True,
            )

        assert request_body is not None
        assert request_body["persist"] is False
        assert request_body["use_memories"] is True
        assert request_body["memory_store_id"] == "AIO_MEMORY_VEC"

    async def test_token_caption(self, mock_st):
        """Token usage metadata triggers a caption display."""
        state = _make_state()

        async def _mock_stream(_messages, metadata):
            metadata["token_usage"] = {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30}
            metadata.update(answer="response", persisted=True)
            yield "response"

        with (
            patch(f"{MODULE}.st", mock_st),
            patch(f"{MODULE}.state", state),
            patch(f"{MODULE}._stream_chat", side_effect=_mock_stream),
        ):
            from client.app.content.chatbot import _handle_chat

            await _handle_chat("test", persist=True, thread_id=None)
        mock_st.caption.assert_called_once()

    async def test_retrieval_degradation_is_visible(self, mock_st):
        state = _make_state()

        async def _mock_stream(_messages, metadata):
            metadata.update(
                answer="response",
                persisted=True,
                memory_degraded=True,
                memory_failure="retrieval",
            )
            yield "response"

        with (
            patch(f"{MODULE}.st", mock_st),
            patch(f"{MODULE}.state", state),
            patch(f"{MODULE}._stream_chat", side_effect=_mock_stream),
        ):
            from client.app.content.chatbot import _handle_chat

            await _handle_chat("test", persist=True, thread_id=None)

        mock_st.warning.assert_called_once_with("Saved memory was unavailable for this reply.")

    async def test_vs_refs_rendered(self, mock_st):
        """Vector search references are rendered when vs_metadata is present."""
        state = _make_state()

        async def _mock_stream(_messages, metadata):
            metadata["vs_metadata"] = {"documents": [{"page_content": "ref"}]}
            metadata.update(answer="answer", persisted=True)
            yield "answer"

        with (
            patch(f"{MODULE}.st", mock_st),
            patch(f"{MODULE}.state", state),
            patch(f"{MODULE}._stream_chat", side_effect=_mock_stream),
            patch(f"{MODULE}.show_vector_search_refs") as mock_refs,
        ):
            from client.app.content.chatbot import _handle_chat

            await _handle_chat("test", persist=True, thread_id=None)
        mock_refs.assert_called_once()

    async def test_sql_metadata_rendered(self, mock_st):
        """SQL metadata is rendered when present."""
        state = _make_state()

        async def _mock_stream(_messages, metadata):
            metadata["sql_metadata"] = {"executed_sql": ["SELECT * FROM drivers"]}
            metadata.update(answer="answer", persisted=True)
            yield "answer"

        with (
            patch(f"{MODULE}.st", mock_st),
            patch(f"{MODULE}.state", state),
            patch(f"{MODULE}._stream_chat", side_effect=_mock_stream),
            patch(f"{MODULE}.show_sql_details") as mock_sql,
        ):
            from client.app.content.chatbot import _handle_chat

            await _handle_chat("test", persist=True, thread_id=None)
        mock_sql.assert_called_once_with({"executed_sql": ["SELECT * FROM drivers"]})

    async def test_http_status_error(self, mock_st):
        """HTTP status error is caught and displayed via st.error."""
        state = _make_state()

        async def _mock_stream(_messages, _metadata):
            raise make_http_error(500, "Server error")
            yield  # pragma: no cover

        with (
            patch(f"{MODULE}.st", mock_st),
            patch(f"{MODULE}.state", state),
            patch(f"{MODULE}._stream_chat", side_effect=_mock_stream),
        ):
            from client.app.content.chatbot import _handle_chat

            await _handle_chat("test", persist=True, thread_id=None)
        mock_st.error.assert_called_once()

    async def test_read_timeout(self, mock_st):
        """Read timeout is caught and shown as timed-out error."""
        state = _make_state()

        async def _mock_stream(_messages, _metadata):
            raise httpx.ReadTimeout("timeout")
            yield  # pragma: no cover

        with (
            patch(f"{MODULE}.st", mock_st),
            patch(f"{MODULE}.state", state),
            patch(f"{MODULE}._stream_chat", side_effect=_mock_stream),
        ):
            from client.app.content.chatbot import _handle_chat

            await _handle_chat("test", persist=True, thread_id=None)
        mock_st.error.assert_called_once()
        assert "timed out" in mock_st.error.call_args[0][0]

    async def test_http_connection_error(self, mock_st):
        """HTTP connection errors are caught instead of surfacing a traceback."""
        state = _make_state()

        async def _mock_stream(_messages, _metadata):
            request = httpx.Request("POST", "https://127.0.0.1:8000/v1/chat/streams")
            raise httpx.ConnectError("certificate verify failed", request=request)
            yield  # pragma: no cover

        with (
            patch(f"{MODULE}.st", mock_st),
            patch(f"{MODULE}.state", state),
            patch(f"{MODULE}._stream_chat", side_effect=_mock_stream),
        ):
            from client.app.content.chatbot import _handle_chat

            await _handle_chat("test", persist=True, thread_id=None)
        mock_st.error.assert_called_once()
        assert "Unable to connect" in mock_st.error.call_args[0][0]

    async def test_runtime_error(self, mock_st):
        """RuntimeError is caught and displayed via st.error."""
        state = _make_state()

        async def _mock_stream(_messages, _metadata):
            raise RuntimeError("Something broke")
            yield  # pragma: no cover

        with (
            patch(f"{MODULE}.st", mock_st),
            patch(f"{MODULE}.state", state),
            patch(f"{MODULE}._stream_chat", side_effect=_mock_stream),
        ):
            from client.app.content.chatbot import _handle_chat

            await _handle_chat("test", persist=True, thread_id=None)
        mock_st.error.assert_called_once()
        assert "Something broke" in mock_st.error.call_args[0][0]


def test_resume_saved_conversation_leaves_incognito():
    from client.app.content.chatbot import _resume_conversation

    state = _make_state({"persist_chat": False, "private_chat_messages": [{}]})
    with patch(f"{MODULE}.state", state), patch(f"{MODULE}.api_patch") as api_patch:
        _resume_conversation("previous-thread")

    api_patch.assert_called_once_with(
        "chat/conversations/previous-thread/resume",
        params={"memory_store_id": "AIO_MEMORY_DEF"},
    )
    assert state["persist_chat"] is True
    assert "private_chat_messages" not in state


def test_conversation_picker_resumes_saved_conversation():
    from client.app.content.chatbot import _choose_conversation

    state = _make_state({"conversation_picker": "saved"})
    with patch(f"{MODULE}.state", state), patch(f"{MODULE}._resume_conversation") as resume:
        _choose_conversation("conversation_picker", None)

    resume.assert_called_once_with("saved", "AIO_MEMORY_DEF")
    assert state["conversation_picker"] is None


def test_new_button_opens_conversation_modal(mock_st):
    from client.app.content.chatbot import _conversation_controls

    row = mock_st.container.return_value
    row.button.side_effect = [True, False, False]
    state = _make_state()
    with (
        patch(f"{MODULE}.st", mock_st),
        patch(f"{MODULE}.state", state),
        patch(f"{MODULE}.api_get", return_value=[]),
        patch(f"{MODULE}._new_conversation") as dialog,
    ):
        _conversation_controls(True, None)

    assert state["creating_conversation"] is True
    dialog.assert_called_once_with([])


def test_new_conversation_selects_persistence_and_store(mock_st):
    from client.app.content.chatbot import _new_conversation

    stores = [
        {
            "memory_store_id": "AIO_MEMORY_DEF",
            "alias": "Default memory",
            "search_strategy": "keyword",
            "embedding_model": None,
            "available": True,
        },
        {
            "memory_store_id": "AIO_MEMORY_VEC",
            "alias": "Semantic memory",
            "search_strategy": "vector",
            "embedding_model": {"provider": "openai", "id": "embed"},
            "available": True,
        },
    ]
    mock_st.checkbox.return_value = True
    mock_st.selectbox.return_value = "AIO_MEMORY_VEC"
    mock_st.button.return_value = True
    with (
        patch(f"{MODULE}.st", mock_st),
        patch(f"{MODULE}.state", _make_state()),
        patch(f"{MODULE}._start_conversation") as start,
    ):
        unwrap(_new_conversation)(stores)

    start.assert_called_once_with(
        persist=True,
        use_memories=True,
        memory_store_id="AIO_MEMORY_VEC",
    )
    assert "openai/embed" in mock_st.selectbox.call_args.kwargs["format_func"]("AIO_MEMORY_VEC")


def test_preferred_memory_store_survives_a_new_client_session():
    from client.app.content.chatbot import _preferred_memory_store

    stores = [
        {"memory_store_id": "AIO_MEMORY_DEF", "available": True},
        {"memory_store_id": "AIO_MEMORY_VEC", "available": True, "preferred": True},
    ]

    assert _preferred_memory_store(stores) == "AIO_MEMORY_VEC"

    stores[1]["available"] = False
    assert _preferred_memory_store(stores) == "AIO_MEMORY_DEF"


def test_forget_all_requires_confirmation_and_resets_conversation(mock_st):
    from client.app.content.memory import _display_forget_all

    mock_st.checkbox.return_value = True
    mock_st.button.return_value = True
    state = _make_state({"persist_chat": False, "memory_store_id": "AIO_MEMORY_VEC", "private_chat_messages": [{}]})
    with (
        patch(f"{MEMORY_MODULE}.st", mock_st),
        patch(f"{MEMORY_MODULE}.state", state),
        patch(f"{MEMORY_MODULE}.api_delete") as api_delete,
    ):
        _display_forget_all()

    api_delete.assert_called_once_with("chat/memory", timeout=60)
    assert state["persist_chat"] is False
    assert state["memory_store_id"] == "AIO_MEMORY_DEF"
    assert "private_chat_messages" not in state


def test_rename_renames_saved_conversation(mock_st):
    from client.app.content.chatbot import _rename_conversation

    mock_st.form_submit_button.return_value = True
    mock_st.text_input.return_value = "  Troubleshooting  "
    with patch(f"{MODULE}.st", mock_st), patch(f"{MODULE}.api_patch") as api_patch:
        unwrap(_rename_conversation)("previous-thread", "Old name")

    api_patch.assert_called_once_with(
        "chat/conversations/previous-thread",
        json={"title": "Troubleshooting"},
        params={"memory_store_id": "AIO_MEMORY_DEF"},
    )
    mock_st.rerun.assert_called_once()


def test_delete_requires_confirm_button(mock_st):
    from client.app.content.chatbot import _delete_conversation

    mock_st.button.return_value = True
    with patch(f"{MODULE}.st", mock_st), patch(f"{MODULE}.api_delete") as api_delete:
        unwrap(_delete_conversation)("previous-thread", "Old name")

    api_delete.assert_called_once_with(
        "chat/conversations/previous-thread",
        params={"memory_store_id": "AIO_MEMORY_DEF"},
        timeout=60,
    )
    mock_st.button.assert_called_once_with("Confirm", type="primary")
    mock_st.rerun.assert_called_once()
