"""
Copyright (c) 2024, 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.
"""
# spell-checker:ignore streamlit selectbox

import asyncio
import json
import logging
import re
from datetime import datetime

import httpx
import streamlit as st
from streamlit import session_state as state

from client.app.core import sidebar
from client.app.core.api import _base_url, _headers, api_delete, api_get, api_patch, api_post
from client.app.core.auth import is_admin
from client.app.core.helpers import format_error
from net_addressing import verify_for_url

LOGGER = logging.getLogger("content.chatbot")
DEFAULT_MEMORY_STORE_ID = "AIO_MEMORY_DEF"


#####################################################
# Functions
#####################################################
_CODE_SPAN_RE = re.compile(r"(```.*?```|`[^`]+`)", re.DOTALL)
_MATH_RE = re.compile(r"(\$\$.+?\$\$|\$(?!\s).+?(?<!\s)\$)", re.DOTALL)


def escape_markdown_latex(text: str) -> str:
    r"""Convert LaTeX math delimiters and escape bare $ signs for Streamlit.

    Skips content inside fenced code blocks and inline code spans.
    Preserves numeric citations like \[1\].
    """
    if not text:
        return text

    def _process_segment(segment: str) -> str:
        # Display math: \[...\] → $$...$$ (skip if content is a numeric citation)
        segment = re.sub(
            r"\\\[(.*?)\\\]",
            lambda m: m.group(0) if re.fullmatch(r"[\d,;\s\-\u2013\u2014]+", m.group(1)) else f"$${m.group(1)}$$",
            segment,
            flags=re.DOTALL,
        )
        # Escape bare $ not part of matched math pairs (before \(...\) conversion
        # so that newly introduced $ delimiters are never subject to escaping)
        math_parts = _MATH_RE.split(segment)
        for i, part in enumerate(math_parts):
            if not _MATH_RE.fullmatch(part):
                math_parts[i] = part.replace("$", r"\$")
        segment = "".join(math_parts)

        # Inline math: \(...\) → $...$ (after bare-$ escaping so spaces are fine)
        segment = re.sub(r"\\\((.*?)\\\)", r"$\1$", segment, flags=re.DOTALL)
        return segment

    # Split on code spans — only process non-code parts
    parts = _CODE_SPAN_RE.split(text)
    for i, part in enumerate(parts):
        if not _CODE_SPAN_RE.fullmatch(part):
            parts[i] = _process_segment(part)
    return "".join(parts)


def _extract_search_query(raw: str) -> str:
    """Extract a display-friendly search query from context_input.

    In the LangGraph runtime the rephrase output is wrapped in LangChain
    content blocks before reaching the retriever, so context_input may be:
      '[{"type":"text","text":"{\\"rephrased_prompt\\":\\"..\\"}","id":"lc_..."}]'
    This unwraps content blocks and/or RephrasePrompt JSON to return the
    actual query string.
    """
    try:
        parsed = json.loads(raw)
        # Unwrap LangChain content blocks
        if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict) and parsed[0].get("type") == "text":
            text = parsed[0]["text"]
            try:
                parsed = json.loads(text)
            except (json.JSONDecodeError, TypeError):
                return text
        # Extract rephrased_prompt from RephrasePrompt dict
        if isinstance(parsed, dict) and "rephrased_prompt" in parsed:
            return parsed["rephrased_prompt"]
    except (json.JSONDecodeError, TypeError, KeyError, IndexError):
        pass
    return raw


def show_vector_search_refs(vs_metadata: dict) -> None:
    """Display vector search document references as popovers with an expander for details."""
    documents = [doc for doc in vs_metadata.get("documents", []) if doc.get("page_content")]
    ref_src: set[str] = set()

    if documents:
        st.markdown("**References:**")
        ref_cols = st.columns([3, 3, 3])

        for i, (ref_col, chunk) in enumerate(zip(ref_cols, documents)):
            similarity_score = chunk.get("metadata", {}).get("similarity_score")
            popover_label = (
                f"Reference {i + 1} ({similarity_score:.2f})" if similarity_score is not None else f"Reference: {i + 1}"
            )

            with ref_col.popover(popover_label):
                LOGGER.debug("Chunk Content: %s", chunk)
                st.subheader("Reference Text", divider="red")
                st.markdown(chunk["page_content"])
                metadata = chunk.get("metadata", {})
                filename = metadata.get("filename")
                if filename:
                    ref_src.add(filename)
                st.subheader("Metadata", divider="red")
                st.markdown(f"Document:  {metadata.get('source', 'N/A')}")
                st.markdown(f"Document Page:  {metadata.get('page_label', 'N/A')}")
                st.markdown(f"Vector Storage Chunk: {metadata.get('page', 'N/A')}")
                st.markdown(
                    f"Similarity Score: {similarity_score:.3f}"
                    if similarity_score is not None
                    else "Similarity Score: N/A"
                )

    with st.expander("Vector Search Details", expanded=False):
        if ref_src:
            st.markdown("**Source Documents:**")
            for link in ref_src:
                st.markdown(f"- {link}")
        if vs_metadata.get("searched_tables"):
            st.markdown("**Tables Searched:**")
            for table in vs_metadata["searched_tables"]:
                st.markdown(f"- {table}")
        if vs_metadata.get("context_input"):
            st.markdown(f"**Search Query:** {_extract_search_query(vs_metadata['context_input'])}")


def show_sql_details(sql_metadata: dict) -> None:
    """Display executed SQL statements for NL2SQL responses."""
    executed_sql = [sql for sql in sql_metadata.get("executed_sql", []) if sql]
    if not executed_sql:
        return

    with st.expander("SQL Details", expanded=False):
        for sql in executed_sql:
            st.markdown("```sql\n" + sql + "\n```")


def _memory_store_params(memory_store_id: str) -> dict[str, str]:
    return {"memory_store_id": memory_store_id}


def _start_conversation(*, persist: bool = True, memory_store_id: str = DEFAULT_MEMORY_STORE_ID) -> None:
    """Start a fresh saved or incognito conversation."""
    if persist:
        try:
            api_patch("chat/history", json={"memory_store_id": memory_store_id})
        except httpx.HTTPError:
            st.toast("Unable to start a persisted conversation. Please retry.", icon="⚠️")
            return
    state.pop("private_chat_messages", None)
    state["persist_chat"] = persist
    state["memory_store_id"] = memory_store_id if persist else DEFAULT_MEMORY_STORE_ID
    state.pop("creating_conversation", None)
    _close_conversation_editor()


def _choose_conversation(selection_key: str, current_thread_id: str | None) -> None:
    choice = state.get(selection_key)
    # New and Incognito are repeatable actions. The displayed label comes from the active chat.
    state[selection_key] = None
    if choice == "new":
        state["creating_conversation"] = True
    elif choice == "incognito":
        _start_conversation(persist=False)
    elif choice and choice != current_thread_id:
        _resume_conversation(choice, state.get("memory_store_id", DEFAULT_MEMORY_STORE_ID))


def _resume_conversation(thread_id: str, memory_store_id: str = DEFAULT_MEMORY_STORE_ID) -> None:
    try:
        api_patch(f"chat/conversations/{thread_id}/resume", params=_memory_store_params(memory_store_id))
    except httpx.HTTPError as exc:
        st.toast(format_error(exc), icon="⚠️")
        return
    state.pop("private_chat_messages", None)
    state["persist_chat"] = True
    state["memory_store_id"] = memory_store_id
    _close_conversation_editor()


def _close_conversation_editor() -> None:
    state.pop("editing_conversation", None)


def _close_new_conversation() -> None:
    state.pop("creating_conversation", None)


def _close_memory_settings() -> None:
    state.pop("show_memory_settings", None)


@st.dialog("Edit conversation", on_dismiss=_close_conversation_editor)
def _edit_conversation(thread_id: str, title: str, memory_store_id: str = DEFAULT_MEMORY_STORE_ID) -> None:
    with st.form("conversation_title"):
        name = st.text_input("Conversation name", value=title, max_chars=100)
        save = st.form_submit_button("Save name")
    if save:
        name = name.strip()
        if not name:
            st.error("Enter a conversation name.")
            return
        try:
            api_patch(
                f"chat/conversations/{thread_id}",
                json={"title": name},
                params=_memory_store_params(memory_store_id),
            )
        except httpx.HTTPError as exc:
            st.error(format_error(exc))
        else:
            _close_conversation_editor()
            st.rerun()
        return

    st.divider()
    confirm = st.checkbox("Permanently delete this conversation")
    if st.button("Delete conversation", type="primary", disabled=not confirm) and confirm:
        try:
            api_delete(
                f"chat/conversations/{thread_id}",
                params=_memory_store_params(memory_store_id),
                timeout=60,
            )
        except httpx.HTTPError as exc:
            st.error(format_error(exc))
        else:
            _close_conversation_editor()
            st.rerun()


def _store_label(store: dict) -> str:
    model = store.get("embedding_model") or {}
    model_label = f" · {model.get('provider')}/{model.get('id')}" if model else ""
    unavailable = " · unavailable" if not store.get("available", False) else ""
    return f"{store['alias']} · {store['search_strategy']}{model_label}{unavailable}"


def _preferred_memory_store(stores: list[dict]) -> str:
    preferred = next(
        (store for store in stores if store.get("preferred") and store.get("available")),
        None,
    )
    return preferred["memory_store_id"] if preferred is not None else DEFAULT_MEMORY_STORE_ID


@st.dialog("New conversation", on_dismiss=_close_new_conversation)
def _new_conversation(stores: list[dict]) -> None:
    persist = st.checkbox("Persist conversation", value=True)
    available = [store for store in stores if store.get("available")]
    selected: str | None = state.get("memory_store_id", DEFAULT_MEMORY_STORE_ID)
    available_ids = [store["memory_store_id"] for store in available]
    if selected not in available_ids:
        selected = DEFAULT_MEMORY_STORE_ID
    if persist:
        if available:
            selected = st.selectbox(
                "Memory store",
                available_ids,
                index=available_ids.index(selected) if selected in available_ids else 0,
                format_func=lambda store_id: _store_label(
                    next(store for store in available if store["memory_store_id"] == store_id)
                ),
            )
        else:
            st.error("Saved conversations are unavailable. Start an incognito conversation or retry later.")
    if st.button("Start conversation", type="primary", disabled=persist and not available):
        _start_conversation(persist=persist, memory_store_id=selected or DEFAULT_MEMORY_STORE_ID)
        st.rerun()


@st.dialog("Memory settings", on_dismiss=_close_memory_settings)
def _memory_settings(stores: list[dict]) -> None:
    for store in stores:
        st.markdown(f"**{_store_label(store)}**")
        if store.get("description"):
            st.caption(store["description"])
        if store.get("unavailable_reason"):
            st.caption(store["unavailable_reason"])

    if is_admin():
        st.divider()
        st.subheader("Create memory store")
        models = [
            model
            for model in state.get("settings", {}).get("model_configs", [])
            if model.get("type") == "embed" and model.get("enabled") and model.get("status") == "available"
        ]
        model_keys = [f"{model['provider']}/{model['id']}" for model in models]
        with st.form("create_memory_store"):
            alias = st.text_input("Name", max_chars=128)
            description = st.text_area("Description (optional)", max_chars=1000)
            model_key = st.selectbox("Embedding model", model_keys, disabled=not model_keys)
            create = st.form_submit_button("Create", disabled=not model_keys)
        if create:
            provider, model_id = model_key.split("/", 1)
            try:
                api_post(
                    "chat/memory-stores",
                    json={
                        "alias": alias,
                        "description": description or None,
                        "embedding_model": {"provider": provider, "id": model_id},
                    },
                    timeout=180,
                )
            except httpx.HTTPError as exc:
                st.error(format_error(exc))
            else:
                st.rerun()

    st.divider()
    confirm = st.checkbox("Permanently forget all my saved conversations and memories")
    if st.button("Forget all", type="primary", disabled=not confirm) and confirm:
        try:
            api_delete("chat/memory", timeout=60)
        except httpx.HTTPError as exc:
            st.error(format_error(exc))
        else:
            state["persist_chat"] = True
            state["memory_store_id"] = DEFAULT_MEMORY_STORE_ID
            state.pop("private_chat_messages", None)
            st.rerun()


def _conversation_controls(
    persist: bool,
    thread_id: str | None,
    memory_store_id: str = DEFAULT_MEMORY_STORE_ID,
    stores: list[dict] | None = None,
) -> None:
    """Choose a chat and edit its title or delete it from a single toolbar."""
    labels = {"new": "New", "incognito": "Incognito"}
    title = ""
    placeholder = "Choose a conversation" if persist else "Incognito"
    try:
        conversations = api_get("chat/conversations", params=_memory_store_params(memory_store_id))
    except httpx.HTTPError:
        conversations = []
        if persist:
            placeholder = "Saved conversations unavailable"

    for conversation in conversations:
        saved_id = conversation["thread_id"]
        name = conversation["title"]
        created_at = conversation["created_at"]
        date = datetime.fromisoformat(created_at).strftime("%d %b %Y %H:%M") if created_at else ""
        labels[saved_id] = name or (f"Conversation from {date}" if date else "Untitled conversation")
        if saved_id == thread_id:
            title = name or ""
            placeholder = labels[saved_id]

    selection_key = "conversation_picker"
    row = st.container(horizontal=True, vertical_alignment="center")
    row.selectbox(
        "Conversation",
        list(labels),
        index=None,
        format_func=labels.__getitem__,
        key=selection_key,
        on_change=_choose_conversation,
        args=(selection_key, thread_id),
        label_visibility="collapsed",
        placeholder=placeholder,
        help=state.get("optimizer_help", {}).get("conversation_picker"),
        width=260,
    )
    if row.button("Edit", disabled=thread_id is None):
        state["editing_conversation"] = thread_id
    if thread_id is not None and state.get("editing_conversation") == thread_id:
        _edit_conversation(thread_id, title, memory_store_id)
    if row.button("Memory"):
        state["show_memory_settings"] = True
    if state.get("creating_conversation"):
        _new_conversation(stores or [])
    if state.get("show_memory_settings"):
        _memory_settings(stores or [])
    if persist:
        store = next((item for item in stores or [] if item["memory_store_id"] == memory_store_id), None)
        suffix = f" · {_store_label(store)}" if store else ""
        st.caption(f"Persisted{suffix}")
    else:
        st.caption("Incognito is active. This chat disappears when you refresh or sign out.")


async def _stream_chat(body: dict, metadata: dict):
    """Async generator that streams SSE chunks from the chat/streams endpoint.

    The *metadata* dict is populated with ``token_usage`` from the completion
    event (if present) so callers can display it after streaming finishes.
    """
    url = f"{_base_url()}/chat/streams"
    headers = _headers()

    async with httpx.AsyncClient(timeout=120, verify=verify_for_url(url)) as client:  # noqa: SIM117
        async with client.stream("POST", url, json=body, headers=headers) as resp:
            try:
                resp.raise_for_status()
            except httpx.HTTPStatusError:
                await resp.aread()
                raise
            buffer = ""
            async for chunk in resp.aiter_text():
                buffer += chunk
                while "\n\n" in buffer:
                    event, buffer = buffer.split("\n\n", 1)
                    for line in event.split("\n"):
                        line = line.strip()  # noqa: PLW2901
                        if not line.startswith("data: "):
                            continue
                        payload = line[len("data: ") :]
                        if payload == "[DONE]":
                            return
                        try:
                            data = json.loads(payload)
                        except json.JSONDecodeError:
                            continue
                        if data.get("type") == "error":
                            raise RuntimeError(data.get("content", "An error occurred"))
                        if data.get("type") == "completion":
                            metadata["answer"] = data["content"]
                            metadata["persisted"] = data.get("persisted", False)
                            metadata["complete"] = data.get("complete", False)
                            for key in (
                                "memory_degraded",
                                "memory_failure",
                                "memory_retryable",
                                "memory_turn_id",
                            ):
                                if data.get(key) is not None:
                                    metadata[key] = data[key]
                            token_usage = data.get("token_usage")
                            if token_usage:
                                metadata["token_usage"] = token_usage
                            vs_metadata = data.get("vs_metadata")
                            if vs_metadata:
                                metadata["vs_metadata"] = vs_metadata
                            sql_metadata = data.get("sql_metadata")
                            if sql_metadata:
                                metadata["sql_metadata"] = sql_metadata
                        if data.get("type") == "stream":
                            yield data.get("content", "")


def _private_history() -> list[dict]:
    """Fit complete, history-eligible pairs within the request budget."""
    messages = state.get("private_chat_messages", [])
    history = []
    remaining = 32_768
    for index in range(len(messages) - 2, -1, -2):
        user, assistant = messages[index : index + 2]
        if not user["history_enabled"]:
            continue
        remaining -= len(user["content"]) + len(assistant["content"])
        if remaining < 0:
            break
        history[0:0] = [{"role": item["role"], "content": item["content"]} for item in (user, assistant)]
    return history


def _save_private_turn(user_input: str, answer: str, metadata: dict) -> None:
    history_enabled = state["settings"]["client_settings"].get("ll_model", {}).get("chat_history", True)
    visible = state.get("private_chat_messages", [])
    visible.extend(
        [
            {"role": "user", "content": user_input, "history_enabled": history_enabled},
            {
                "role": "assistant",
                "content": answer,
                **{k: metadata[k] for k in ("token_usage", "sql_metadata", "vs_metadata") if k in metadata},
            },
        ]
    )
    state["private_chat_messages"] = visible[-40:]


def _show_turn_metadata(metadata: dict) -> None:
    if metadata.get("memory_degraded"):
        if metadata.get("memory_failure") == "retrieval":
            st.warning("Saved memory was unavailable for this reply.")
        elif metadata.get("memory_failure") == "persistence":
            st.warning("This reply was not saved. You can retry without rerunning the model.")
    token_usage = metadata.get("token_usage")
    if token_usage:
        st.caption(
            f"Token usage: {token_usage['prompt_tokens']} prompt"
            f" + {token_usage['completion_tokens']} completion"
            f" = {token_usage['total_tokens']} total"
        )
    resp_vs_meta = metadata.get("vs_metadata")
    if resp_vs_meta:
        show_vector_search_refs(resp_vs_meta)
    resp_sql_meta = metadata.get("sql_metadata")
    if resp_sql_meta:
        show_sql_details(resp_sql_meta)


async def _handle_chat(
    user_input: str,
    *,
    persist: bool,
    thread_id: str | None,
    memory_store_id: str = DEFAULT_MEMORY_STORE_ID,
) -> bool:
    """Handle chat input with animated thinking indicator and streaming response."""
    with st.chat_message("assistant"):
        try:
            placeholder = st.empty()
            full_response = ""
            metadata: dict = {}

            # Animated thinking indicator
            async def animate_thinking():
                dots = 0
                while True:
                    placeholder.markdown(f"🤔 Thinking{'.' * (dots % 4)}")
                    dots += 1
                    await asyncio.sleep(0.5)

            thinking_task = asyncio.create_task(animate_thinking())

            try:
                messages = [] if persist else _private_history()
                messages.append({"role": "user", "content": user_input})
                body = {"messages": messages, "persist": persist, "thread_id": thread_id}
                if persist:
                    body["memory_store_id"] = memory_store_id
                async for chunk in _stream_chat(body, metadata):
                    if thinking_task and not thinking_task.done():
                        thinking_task.cancel()
                        thinking_task = None
                    full_response += chunk
                    placeholder.markdown(escape_markdown_latex(full_response))
            finally:
                if thinking_task and not thinking_task.done():
                    thinking_task.cancel()

            if "answer" not in metadata:
                raise RuntimeError("The response ended before chat completed.")
            answer = metadata.pop("answer")
            placeholder.markdown(escape_markdown_latex(answer))
            if persist and answer and not metadata["persisted"] and not metadata.get("memory_degraded"):
                st.warning("This reply was not saved to conversation history.")
            if not persist and metadata["complete"]:
                _save_private_turn(user_input, answer, metadata)

            _show_turn_metadata(metadata)
            return metadata["persisted"]
        except httpx.HTTPStatusError as exc:
            st.error(format_error(exc), icon="🚨")
        except httpx.ReadTimeout:
            st.error("Response timed out. Please try again.")
        except httpx.HTTPError as exc:
            LOGGER.warning("Chat stream request failed: %s", exc)
            st.error("Unable to connect to the server. Please check that the server is running.")
        except RuntimeError as exc:
            st.error(format_error(str(exc)), icon="🚨")
    return False


#####################################################
# Sidebar
#####################################################
sidebar.toolkit_sidebar()
sidebar.history_sidebar()
model_options = sidebar.lm_sidebar()
sidebar.vector_search_sidebar()
#####################################################
# Chat Area
#####################################################
if not model_options:
    st.error("No language models are configured and/or enabled. Disabling Client.", icon="🛑")
    st.stop()

if not state.get("enable_client", True):
    st.stop()

persist_chat = state.get("persist_chat", True)
memory_store_id = state.get("memory_store_id", DEFAULT_MEMORY_STORE_ID)
try:
    memory_stores = api_get("chat/memory-stores")
except httpx.HTTPError:
    memory_stores = []
if "memory_store_id" not in state:
    memory_store_id = _preferred_memory_store(memory_stores)
    state["memory_store_id"] = memory_store_id
thread_id = None
if persist_chat:
    try:
        conversation = api_get("chat/history", params=_memory_store_params(memory_store_id))
        chat_messages = conversation["messages"]
        thread_id = conversation["thread_id"]
        memory_store_id = conversation["memory_store_id"]
        state["memory_store_id"] = memory_store_id
    except httpx.HTTPError:
        _conversation_controls(persist_chat, None, memory_store_id, memory_stores)
        st.error("Conversation history is unavailable. Refresh the page or choose Incognito to keep chatting.")
        st.stop()
else:
    chat_messages = state.get("private_chat_messages", [])

_conversation_controls(persist_chat, thread_id, memory_store_id, memory_stores)
st.chat_message("assistant").write("Hello, how can I help you?")

for msg in chat_messages:
    with st.chat_message(msg["role"]):
        st.markdown(escape_markdown_latex(msg["content"]))
        _show_turn_metadata(msg)

if prompt := st.chat_input("Ask a question...", disabled=not model_options, max_chars=None if persist_chat else 32_768):
    with st.chat_message("user"):
        st.markdown(prompt)

    saved = asyncio.run(
        _handle_chat(
            prompt,
            persist=persist_chat,
            thread_id=thread_id,
            memory_store_id=memory_store_id,
        )
    )
    if saved and not chat_messages:
        st.rerun()
