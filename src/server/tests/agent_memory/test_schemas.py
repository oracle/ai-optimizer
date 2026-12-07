"""Tests for Agent Memory store metadata."""

from uuid import uuid4

import pytest
from pydantic import ValidationError

from server.app.agent_memory.schemas import (
    DEFAULT_MEMORY_STORE_ID,
    MAX_MEMORY_STORE_ID_LENGTH,
    MEMORY_STORE_ID_PREFIX,
    MemoryEmbeddingModel,
    MemoryStoreConfig,
    default_memory_store,
)
from server.app.models.schemas import ModelIdentity


@pytest.mark.unit
def test_default_store_is_stable_keyword_store_without_embedding_model():
    store = default_memory_store()

    assert store.memory_store_id == DEFAULT_MEMORY_STORE_ID
    assert store.search_strategy == "keyword"
    assert store.embedding_model is None
    assert store.embedding_dimension is None


@pytest.mark.unit
def test_generated_store_id_uses_memory_prefix():
    store = MemoryStoreConfig(alias="Experiment")

    assert store.memory_store_id.startswith(MEMORY_STORE_ID_PREFIX)
    assert store.memory_store_id != DEFAULT_MEMORY_STORE_ID
    assert len(store.memory_store_id) <= MAX_MEMORY_STORE_ID_LENGTH


@pytest.mark.unit
def test_vector_store_derives_strategy_and_records_creation_metadata():
    creator = uuid4()
    store = MemoryStoreConfig(
        alias="OpenAI experiment",
        embedding_model=MemoryEmbeddingModel(provider="openai", id="text-embedding-3-small"),
        embedding_dimension=1536,
        created_by=creator,
    )

    assert store.search_strategy == "vector"
    assert store.embedding_model is not None
    assert store.embedding_model.model_dump() == {"provider": "openai", "id": "text-embedding-3-small"}
    assert store.embedding_dimension == 1536
    assert store.created_by == creator
    assert store.created_at.tzinfo is not None


@pytest.mark.unit
@pytest.mark.parametrize(
    ("model", "dimension", "message"),
    [
        (None, 1536, "embedding_dimension requires embedding_model"),
        (ModelIdentity(provider="openai", id="embed"), None, "embedding_dimension is required"),
        (ModelIdentity(provider="openai", id=None), 1536, "embedding_model requires provider and id"),
    ],
)
def test_embedding_contract_rejects_incomplete_metadata(model, dimension, message):
    with pytest.raises(ValidationError, match=message):
        MemoryStoreConfig(alias="Invalid", embedding_model=model, embedding_dimension=dimension)


@pytest.mark.unit
def test_store_and_recorded_model_are_immutable():
    store = MemoryStoreConfig(
        alias="Cohere experiment",
        embedding_model=MemoryEmbeddingModel(provider="cohere", id="embed-english-v3.0"),
        embedding_dimension=1024,
    )

    with pytest.raises(ValidationError):
        store.alias = "Changed"
    model = store.embedding_model
    assert model is not None
    with pytest.raises(ValidationError):
        model.id = "replacement"


@pytest.mark.unit
def test_search_strategy_is_not_caller_configurable():
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        MemoryStoreConfig.model_validate({"alias": "Invalid", "search_strategy": "vector"})
