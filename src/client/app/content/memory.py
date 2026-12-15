"""
Copyright (c) 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.
"""

import time

import httpx
import streamlit as st
from streamlit import session_state as state

from client.app.core.api import api_delete, api_get, api_patch, api_post
from client.app.core.helpers import format_error

DEFAULT_MEMORY_STORE_ID = "AIO_MEMORY_DEF"
_MEMORY_STORES_CACHE_SECONDS = 30.0
MEMORY_TYPE_LABELS = {
    "memory": "Memory — general context",
    "fact": "Fact — information to retain",
    "preference": "Preference — a preferred way of working",
    "guideline": "Guideline — a rule to follow",
}


def _store_label(store: dict) -> str:
    model = store.get("embedding_model") or {}
    model_label = f" · {model.get('provider')}/{model.get('id')}" if model else ""
    return f"{store['alias']} · {store['search_strategy']}{model_label}"


def load_memory_stores() -> list[dict]:
    """Return briefly cached store metadata shared by the Chat and Memory tabs."""
    now = time.monotonic()
    cached = state.get("_chat_cache_memory_stores")
    if cached is not None and now - cached[0] < _MEMORY_STORES_CACHE_SECONDS:
        return cached[1]
    stores = api_get("chat/memory-stores")
    state["_chat_cache_memory_stores"] = (now, stores)
    return stores


def _display_relationships(relationships: list[dict]) -> None:
    if not relationships:
        return
    st.markdown("**Relationships**")
    for relationship in relationships:
        source = relationship["source_content"] or relationship["source_memory_id"]
        target = relationship["target_content"] or relationship["target_memory_id"]
        st.markdown(f"- {source} **{relationship['relation_type']}** {target}")


def _close_memory_dialogs() -> None:
    state.pop("adding_memory", None)
    state.pop("editing_memory", None)
    state.pop("forgetting_memory", None)


def _expiry_fields(prefix: str, ttl_days: int | None = None) -> int | None:
    expires = st.checkbox("Expiry", value=ttl_days is not None, key=f"{prefix}_expiry")
    if not expires:
        return None
    return int(
        st.number_input(
            "Days",
            min_value=1,
            max_value=36_500,
            value=ttl_days or 30,
            key=f"{prefix}_ttl_days",
        )
    )


@st.dialog("Add memory", on_dismiss=_close_memory_dialogs)
def _add_memory(memory_store_id: str) -> None:
    with st.form("add_saved_memory"):
        memory_type = st.selectbox(
            "Type",
            list(MEMORY_TYPE_LABELS),
            format_func=MEMORY_TYPE_LABELS.__getitem__,
            help=state.get("optimizer_help", {}).get("memory_type"),
        )
        content = st.text_area("Memory", max_chars=65_536)
        ttl_days = _expiry_fields("add_memory")
        save = st.form_submit_button("Save", type="primary")
    if save:
        try:
            api_post(
                "chat/memories",
                params={"memory_store_id": memory_store_id},
                json={"content": content, "memory_type": memory_type, "ttl_days": ttl_days},
                timeout=60,
            )
        except httpx.HTTPError as exc:
            st.error(format_error(exc))
        else:
            _close_memory_dialogs()
            st.rerun()


@st.dialog("Edit memory", on_dismiss=_close_memory_dialogs)
def _edit_memory(memory_store_id: str, memory: dict) -> None:
    with st.form("edit_saved_memory"):
        content = st.text_area("Memory", value=memory["content"], max_chars=65_536)
        ttl_days = _expiry_fields("edit_memory", memory.get("ttl_days"))
        save = st.form_submit_button("Save", type="primary")
    if save:
        try:
            api_patch(
                f"chat/memories/{memory['memory_id']}",
                params={"memory_store_id": memory_store_id},
                json={"content": content, "ttl_days": ttl_days},
                timeout=60,
            )
        except httpx.HTTPError as exc:
            st.error(format_error(exc))
        else:
            _close_memory_dialogs()
            st.rerun()


@st.dialog("Forget memory", on_dismiss=_close_memory_dialogs)
def _forget_memory(memory_store_id: str, memory: dict) -> None:
    st.warning(f'Permanently forget "{memory["content"][:150]}"?')
    if st.button("Confirm", type="primary"):
        try:
            api_delete(
                f"chat/memories/{memory['memory_id']}",
                params={"memory_store_id": memory_store_id},
                timeout=60,
            )
        except httpx.HTTPError as exc:
            st.error(format_error(exc))
        else:
            _close_memory_dialogs()
            st.rerun()


def _select_memory_store() -> str | None:
    try:
        stores = load_memory_stores()
    except httpx.HTTPError as exc:
        st.error(format_error(exc))
        return None
    available = [store for store in stores if store.get("available")]
    if not available:
        st.info("No memory stores are available.")
        return None

    store_ids = [store["memory_store_id"] for store in available]
    store_labels = {store["memory_store_id"]: _store_label(store) for store in available}
    selected = state.get("memory_page_store_id")
    if selected not in store_ids:
        preferred = next((store for store in available if store.get("preferred")), available[0])
        selected = preferred["memory_store_id"]
        state["memory_page_store_id"] = selected
    return st.selectbox(
        "Memory Store",
        store_ids,
        index=store_ids.index(selected),
        format_func=store_labels.__getitem__,
        key="memory_page_store_id",
    )


def _display_memory_records(memory_store_id: str, memories: list[dict]) -> None:
    if not memories:
        st.info("No saved memories found.")
        return
    for memory in memories:
        content = memory["content"] or "Untitled memory"
        label = f"{memory['memory_type'].title()} · {content[:100]}"
        with st.expander(label):
            st.write(content)
            details = [memory["status"]]
            if memory.get("timestamp"):
                details.append(memory["timestamp"])
            if memory.get("ttl_days"):
                details.append(f"{memory['ttl_days']} day expiry")
            st.caption(" · ".join(details))
            _display_relationships(memory.get("relationships", []))
            actions = st.container(horizontal=True)
            if actions.button("Edit", key=f"edit_memory_{memory['memory_id']}"):
                state["editing_memory"] = memory
            if actions.button("Forget", key=f"forget_memory_{memory['memory_id']}"):
                state["forgetting_memory"] = memory

    editing = state.get("editing_memory")
    forgetting = state.get("forgetting_memory")
    if editing:
        _edit_memory(memory_store_id, editing)
    elif forgetting:
        _forget_memory(memory_store_id, forgetting)


def _display_saved_memories() -> None:
    heading = st.container(horizontal=True, vertical_alignment="center")
    heading.subheader("Saved Memories")
    memory_store_id = _select_memory_store()
    if memory_store_id is None:
        return
    if heading.button("Add"):
        state["adding_memory"] = True
    query = st.text_input("Search", max_chars=16_384)
    params: dict[str, str] = {"memory_store_id": memory_store_id}
    if query.strip():
        params["query"] = query.strip()
    try:
        memories = api_get("chat/memories", params=params, timeout=60)
    except httpx.HTTPError as exc:
        st.error(format_error(exc))
        return

    if state.get("adding_memory"):
        _add_memory(memory_store_id)
    _display_memory_records(memory_store_id, memories)


def _display_forget_all() -> None:
    st.subheader("Forget All")
    st.write("Remove all of your saved conversations and memories from every memory store.")
    confirm = st.checkbox("Permanently forget all my saved conversations and memories")
    if st.button("Forget all", type="primary", disabled=not confirm) and confirm:
        try:
            api_delete("chat/memory", timeout=60)
        except httpx.HTTPError as exc:
            st.error(format_error(exc))
        else:
            for key in list(state):
                if isinstance(key, str) and key.startswith("_chat_cache_"):
                    state.pop(key, None)
            state["persist_chat"] = False
            state["memory_store_id"] = DEFAULT_MEMORY_STORE_ID
            state.pop("private_chat_messages", None)
            st.rerun()


def display_memory(*, show_header: bool = True) -> None:
    """Display controls for the signed-in user's saved memory."""
    if show_header:
        st.header("Memory", divider="red")
    _display_saved_memories()
    st.divider()
    _display_forget_all()


if __name__ == "__main__":
    display_memory()
