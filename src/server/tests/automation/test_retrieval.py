"""Tests for exact automation vector-store selection."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import oracledb
import pytest
from langchain_oracledb.vectorstores.oraclevs import DistanceStrategy

from server.app.automation import retrieval
from server.app.automation.schemas import VectorStoreBinding
from server.app.core.schemas import ClientSettings
from server.app.database.config import close_pool, create_pool, create_sync_connection
from server.app.embed.schemas import DoclingDocumentChunk, VectorStoreConfig
from server.app.embed.vector_store import _populate_vs_sync
from server.app.models.schemas import ModelIdentity
from server.tests.conftest import make_core_db_config
from server.tests.embed.test_local_replacement import LocalEmbeddings


@pytest.mark.unit
async def test_missing_selected_store_fails_without_fallback(monkeypatch):
    database = SimpleNamespace(alias="CORE", managed_by=None, usable=True, pool=object(), vector_stores=[])
    monkeypatch.setattr(retrieval.settings, "database_configs", [database])
    monkeypatch.setattr(retrieval, "ensure_workspace", AsyncMock())
    monkeypatch.setattr(
        retrieval,
        "resolve_client",
        lambda _key: SimpleNamespace(deep_data_security=SimpleNamespace(enabled=False)),
    )
    search = AsyncMock()
    monkeypatch.setattr(retrieval, "_search_table", search)
    with pytest.raises(ValueError, match="Selected vector store"):
        await retrieval.retrieve_context(
            (VectorStoreBinding(database_alias="CORE", vector_store="MISSING"),), "question", uuid4()
        )
    search.assert_not_awaited()


@pytest.mark.integration
@pytest.mark.db
async def test_real_oracle_retrieval_searches_only_selected_table(oracle_db_container, monkeypatch):
    del oracle_db_container
    config = make_core_db_config()
    config.pool = await create_pool(config)
    config.usable = True
    identity = ModelIdentity(provider="local", id="deterministic")
    stores = [
        VectorStoreConfig(
            vector_store=f"PYTEST_RAG_{uuid4().hex[:12].upper()}",
            embedding_model=identity,
            distance_strategy=DistanceStrategy.COSINE,
            index_type="HNSW",
        )
        for _ in range(2)
    ]
    connection = create_sync_connection(config)
    try:
        for store, text in zip(stores, ("chosen source", "private unselected source"), strict=True):
            _populate_vs_sync(
                config,
                store,
                LocalEmbeddings(),
                [DoclingDocumentChunk(text, {"id": uuid4().hex, "filename": "sample.txt"})],
            )
        config.vector_stores = stores
        monkeypatch.setattr(retrieval.settings, "database_configs", [config])
        monkeypatch.setattr(retrieval, "ensure_workspace", AsyncMock())
        client = ClientSettings()
        client.vector_search.score_threshold = 0
        monkeypatch.setattr(retrieval, "resolve_client", lambda _key: client)
        monkeypatch.setattr(retrieval, "get_client_embed", lambda *_args: LocalEmbeddings())
        monkeypatch.setattr(retrieval, "find_model", lambda *_args, **_kwargs: SimpleNamespace(status="available"))
        monkeypatch.setattr(retrieval, "get_oci_profile", lambda *_args: None)
        assert stores[0].vector_store
        result = await retrieval.retrieve_context(
            (VectorStoreBinding(database_alias="CORE", vector_store=stores[0].vector_store),),
            "chosen source",
            uuid4(),
        )
        assert "chosen source" in result
        assert "private unselected source" not in result
    finally:
        for store in stores:
            try:
                with connection.cursor() as cursor:
                    cursor.execute(f'DROP TABLE "{store.vector_store}" PURGE')
            except oracledb.DatabaseError as exc:
                if exc.args[0].code != 942:
                    raise
        connection.close()
        await close_pool(config.pool)


async def test_job_does_not_reuse_interactive_dds_connection(monkeypatch):
    store = SimpleNamespace(vector_store="DOCS", embedding_model=object(), distance_strategy="cosine")
    database = SimpleNamespace(alias="APP", managed_by=None, usable=True, pool=object(), vector_stores=[store])
    monkeypatch.setattr(retrieval.settings, "database_configs", [database])
    monkeypatch.setattr(retrieval, "ensure_workspace", AsyncMock())
    monkeypatch.setattr(
        retrieval,
        "resolve_client",
        lambda _key: SimpleNamespace(deep_data_security=SimpleNamespace(enabled=True, base_alias="APP")),
    )
    search = AsyncMock()
    monkeypatch.setattr(retrieval, "_search_table", search)
    with pytest.raises(ValueError, match="cannot reuse"):
        await retrieval.retrieve_context((VectorStoreBinding(database_alias="APP", vector_store="DOCS"),), "q", uuid4())
    search.assert_not_awaited()
