"""Tests for memory-store embedding model resolution."""

import pytest

from server.app.agent_memory.models import MemoryStoreModelUnavailableError, resolve_store_embedding_model
from server.app.agent_memory.schemas import MemoryEmbeddingModel, MemoryStoreConfig, default_memory_store
from server.app.models.schemas import ModelConfig


def _vector_store() -> MemoryStoreConfig:
    return MemoryStoreConfig(
        alias="Experiment",
        embedding_model=MemoryEmbeddingModel(provider="openai", id="text-embedding-3-small"),
        embedding_dimension=1536,
    )


def _model(**updates) -> ModelConfig:
    values = {
        "type": "embed",
        "provider": "openai",
        "id": "text-embedding-3-small",
        "enabled": True,
        "status": "available",
    }
    values.update(updates)
    return ModelConfig(**values)


@pytest.mark.unit
def test_keyword_store_needs_no_embedding_models():
    assert resolve_store_embedding_model(default_memory_store(), []) is None


@pytest.mark.unit
def test_vector_store_resolves_exact_available_embedding_model():
    model = _model()

    assert resolve_store_embedding_model(_vector_store(), [_model(id="other"), model]) is model


@pytest.mark.unit
@pytest.mark.parametrize(
    ("models", "message"),
    [
        ([], "not configured"),
        ([_model(enabled=False)], "disabled"),
        ([_model(status="unreachable")], "not available"),
        ([_model(type="ll")], "not configured"),
    ],
)
def test_vector_store_rejects_unusable_recorded_model(models, message):
    with pytest.raises(MemoryStoreModelUnavailableError, match=message):
        resolve_store_embedding_model(_vector_store(), models)


@pytest.mark.unit
def test_vector_store_never_substitutes_a_different_model():
    with pytest.raises(MemoryStoreModelUnavailableError, match="not configured"):
        resolve_store_embedding_model(_vector_store(), [_model(id="replacement")])


@pytest.mark.unit
def test_adapter_validation_receives_recorded_dimension():
    calls = []

    def validate(model, dimension):
        calls.append((model.id, dimension))

    resolve_store_embedding_model(_vector_store(), [_model()], adapter_validator=validate)

    assert calls == [("text-embedding-3-small", 1536)]


@pytest.mark.unit
def test_adapter_failure_is_sanitized():
    def reject(_model, _dimension):
        raise ValueError("provider secret detail")

    with pytest.raises(MemoryStoreModelUnavailableError, match="not supported") as exc_info:
        resolve_store_embedding_model(_vector_store(), [_model()], adapter_validator=reject)

    assert "provider secret detail" not in str(exc_info.value)
