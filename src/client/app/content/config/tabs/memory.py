"""
Copyright (c) 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.
"""

import httpx
import streamlit as st
from streamlit import session_state as state

from client.app.core.api import api_delete, api_get, api_post
from client.app.core.auth import is_admin, locked_notice
from client.app.core.helpers import format_error

DEFAULT_MEMORY_STORE_ID = "AIO_MEMORY_DEF"


def _store_label(store: dict) -> str:
    model = store.get("embedding_model") or {}
    model_label = f" · {model.get('provider')}/{model.get('id')}" if model else ""
    unavailable = " · unavailable" if not store.get("available", False) else ""
    return f"{store['alias']} · {store['search_strategy']}{model_label}{unavailable}"


def _close_delete_memory_store() -> None:
    state.pop("deleting_memory_store", None)


@st.dialog("Delete memory store", on_dismiss=_close_delete_memory_store)
def _delete_memory_store(store: dict) -> None:
    st.warning(f'Permanently delete "{store["alias"]}" and its saved conversations and memories for every user?')
    if st.button("Confirm", type="primary"):
        try:
            api_delete(f"chat/memory-stores/{store['memory_store_id']}", timeout=180)
        except httpx.HTTPError as exc:
            st.error(format_error(exc))
        else:
            state.pop("_chat_cache_memory_stores", None)
            if state.get("memory_store_id") == store["memory_store_id"]:
                state["persist_chat"] = False
                state["memory_store_id"] = DEFAULT_MEMORY_STORE_ID
                state.pop("private_chat_messages", None)
            _close_delete_memory_store()
            st.rerun()


def _display_memory_stores(stores: list[dict]) -> None:
    st.subheader("Memory stores")
    for store in stores:
        label, action = st.columns([8, 2], vertical_alignment="center")
        label.markdown(f"**{_store_label(store)}**")
        if store["memory_store_id"] == DEFAULT_MEMORY_STORE_ID:
            action.caption("Default store")
        elif action.button("Delete", key=f"delete_memory_store_{store['memory_store_id']}"):
            state["deleting_memory_store"] = store["memory_store_id"]
        if store.get("description"):
            st.caption(store["description"])
        if store.get("unavailable_reason"):
            st.caption(store["unavailable_reason"])
    selected = state.get("deleting_memory_store")
    store = next((item for item in stores if item["memory_store_id"] == selected), None)
    if store is not None:
        _delete_memory_store(store)


def _display_create_memory_store() -> None:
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
            state.pop("_chat_cache_memory_stores", None)
            st.rerun()


def display_memory() -> None:
    """Display administrator-managed memory stores."""
    locked_notice()
    st.header("Memory", divider="red")
    if not is_admin():
        return

    try:
        stores = api_get("chat/memory-stores")
    except httpx.HTTPError as exc:
        st.error(format_error(exc))
        stores = []
    _display_memory_stores(stores)

    st.divider()
    _display_create_memory_store()
