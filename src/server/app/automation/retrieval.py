"""Retrieve documents only from a task's explicitly selected vector stores."""

import json
from uuid import UUID

from server.app.auth.models import workspace_key
from server.app.auth.workspace import ensure_workspace
from server.app.core.settings import resolve_client, settings
from server.app.database.config import resolve_effective_tool_alias
from server.app.mcp.tools.schemas import get_oci_profile
from server.app.mcp.tools.vs_retriever import _search_table
from server.app.models.litellm_utils import find_model, get_client_embed

from .schemas import VectorStoreBinding


async def retrieve_context(bindings: tuple[VectorStoreBinding, ...], question: str, user_id: UUID) -> str:
    documents = []
    workspace = workspace_key(user_id)
    await ensure_workspace(workspace)
    client_settings = resolve_client(workspace)
    for binding in bindings:
        database = next(
            (
                item
                for item in settings.database_configs
                if item.alias.casefold() == binding.database_alias.casefold() and not item.managed_by
            ),
            None,
        )
        if database is None or not database.usable or database.pool is None:
            raise ValueError(f"Selected database {binding.database_alias} is unavailable")
        store = next(
            (
                item
                for item in database.vector_stores
                if item.vector_store and item.vector_store.casefold() == binding.vector_store.casefold()
            ),
            None,
        )
        if (
            store is None
            or store.vector_store is None
            or store.embedding_model is None
            or store.distance_strategy is None
        ):
            raise ValueError(f"Selected vector store {binding.vector_store} is unavailable")
        search_database = database
        dds = client_settings.deep_data_security
        if dds.enabled and dds.base_alias and dds.base_alias.casefold() == database.alias.casefold():
            if client_settings.database.alias.casefold() != database.alias.casefold():
                raise ValueError("Deep Data Security workspace does not match the selected database")
            effective_alias = resolve_effective_tool_alias(workspace)
            search_database = next(
                (item for item in settings.database_configs if item.alias.casefold() == effective_alias.casefold()),
                None,
            )
            if search_database is None or not search_database.usable or search_database.pool is None:
                raise ValueError("The selected store's Deep Data Security connection is unavailable")
        identity = store.embedding_model
        model = find_model(identity.provider or "", identity.id or "", model_type="embed", enabled_only=True)
        if model is None or model.status != "available":
            raise ValueError(f"Embedding model for {binding.vector_store} is unavailable")
        embed = get_client_embed(identity, get_oci_profile(workspace))
        pool = search_database.pool
        if pool is None:
            raise ValueError("The selected database connection is unavailable")
        async with pool.acquire() as conn:
            results = await _search_table(
                store.vector_store,
                question,
                conn,
                embed,
                client_settings.vector_search,
                store.distance_strategy,
            )
        documents.extend(results)
    result = json.dumps(documents, ensure_ascii=False, default=str)
    if len(result.encode("utf-8")) > 128_000:
        raise ValueError("Selected vector store results exceed the context limit")
    return result
