"""Embedding-model validation for vector-backed memory stores."""

from collections.abc import Callable, Sequence

from server.app.models.connectivity import canonical_model_id
from server.app.models.schemas import ModelConfig, ModelIdentity

from .schemas import MemoryStoreConfig

EmbeddingAdapterValidator = Callable[[ModelConfig, int], None]


class MemoryStoreModelUnavailableError(RuntimeError):
    """Raised when a vector store's recorded embedding model cannot be used."""


def _identity_key(identity: ModelIdentity) -> tuple[str, str] | None:
    if not identity.provider or not identity.id:
        return None
    return (identity.provider.casefold(), canonical_model_id(identity.provider, identity.id))


def resolve_store_embedding_model(
    store: MemoryStoreConfig,
    model_configs: Sequence[ModelConfig],
    *,
    adapter_validator: EmbeddingAdapterValidator | None = None,
) -> ModelConfig | None:
    """Resolve and validate the exact model recorded by a memory store.

    Keyword stores deliberately resolve no model. Vector stores never fall back
    to another configured model, so disabling or replacing a model cannot
    silently change the vectors' interpretation.
    """
    if store.embedding_model is None:
        return None

    expected_key = _identity_key(store.embedding_model)
    model = next(
        (
            candidate
            for candidate in model_configs
            if candidate.type == "embed" and _identity_key(candidate) == expected_key
        ),
        None,
    )
    if model is None:
        raise MemoryStoreModelUnavailableError("The memory store's embedding model is not configured")
    if not model.enabled:
        raise MemoryStoreModelUnavailableError("The memory store's embedding model is disabled")
    if model.status != "available":
        raise MemoryStoreModelUnavailableError("The memory store's embedding model is not available")

    dimension = store.embedding_dimension
    if dimension is None:  # Defensive: MemoryStoreConfig validation already enforces this.
        raise MemoryStoreModelUnavailableError("The memory store has no recorded embedding dimension")
    if adapter_validator is not None:
        try:
            adapter_validator(model, dimension)
        except Exception:
            raise MemoryStoreModelUnavailableError(
                "The memory store's embedding model is not supported by the Agent Memory adapter"
            ) from None
    return model
