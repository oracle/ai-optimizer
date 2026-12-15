"""Application-owned Agent Memory store metadata."""

from datetime import datetime, timezone
from secrets import choice
from string import ascii_uppercase, digits
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator, model_validator

from server.app.models.schemas import ModelIdentity

MEMORY_STORE_ID_PREFIX = "AIO_MEMORY_"
DEFAULT_MEMORY_STORE_ID = f"{MEMORY_STORE_ID_PREFIX}DEF"
MAX_CONVERSATION_TITLE_LENGTH = 100
MAX_MEMORY_STORE_ID_LENGTH = 16
MAX_MEMORY_MESSAGE_CHARS = 65_536
MAX_RECENT_MEMORY_MESSAGES = 40
MAX_SAVED_CONVERSATIONS = 100
MemorySearchStrategy = Literal["keyword", "vector"]


def generate_memory_store_id() -> str:
    """Return an application-owned identifier suitable for an SDK store."""
    suffix_length = MAX_MEMORY_STORE_ID_LENGTH - len(MEMORY_STORE_ID_PREFIX)
    return f"{MEMORY_STORE_ID_PREFIX}{''.join(choice(ascii_uppercase + digits) for _ in range(suffix_length))}"


class MemoryEmbeddingModel(ModelIdentity):
    """Embedding identity recorded immutably with a memory store."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class MemoryStoreConfig(BaseModel):
    """Immutable metadata needed to open one Agent Memory store.

    Retrieval strategy is derived from the presence of an embedding model. This
    keeps keyword stores independent of model availability and prevents callers
    from declaring a strategy that conflicts with the stored model contract.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    memory_store_id: str = Field(
        default_factory=generate_memory_store_id,
        description="Generated Agent Memory store identifier",
        json_schema_extra={"readOnly": True},
    )
    alias: str = Field(min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=1000)
    embedding_model: MemoryEmbeddingModel | None = None
    embedding_dimension: int | None = Field(default=None, gt=0)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    created_by: UUID | None = None

    @field_validator("embedding_model", mode="before")
    @classmethod
    def _copy_embedding_model(cls, value: ModelIdentity | dict | None) -> ModelIdentity | dict | None:
        if isinstance(value, ModelIdentity):
            return value.model_dump()
        return value

    @field_validator("memory_store_id")
    @classmethod
    def _validate_memory_store_id(cls, value: str) -> str:
        if len(value) > MAX_MEMORY_STORE_ID_LENGTH:
            raise ValueError(f"memory_store_id must be at most {MAX_MEMORY_STORE_ID_LENGTH} characters")
        if not value.startswith(MEMORY_STORE_ID_PREFIX):
            raise ValueError(f"memory_store_id must start with {MEMORY_STORE_ID_PREFIX}")
        suffix = value.removeprefix(MEMORY_STORE_ID_PREFIX)
        allowed = frozenset(ascii_uppercase + digits + "_")
        if not suffix or any(character not in allowed for character in suffix):
            raise ValueError("memory_store_id must contain only uppercase letters, digits, and underscores")
        return value

    @field_validator("alias")
    @classmethod
    def _normalize_alias(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("alias must not be blank")
        return value

    @field_validator("description")
    @classmethod
    def _normalize_description(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        return value or None

    @model_validator(mode="after")
    def _validate_embedding_contract(self) -> "MemoryStoreConfig":
        if self.embedding_model is None:
            if self.embedding_dimension is not None:
                raise ValueError("embedding_dimension requires embedding_model")
            return self

        if not self.embedding_model.provider or not self.embedding_model.id:
            raise ValueError("embedding_model requires provider and id")
        if self.embedding_dimension is None:
            raise ValueError("embedding_dimension is required for a vector-backed memory store")
        return self

    @computed_field  # type: ignore[prop-decorator]
    @property
    def search_strategy(self) -> MemorySearchStrategy:
        """Derive retrieval behavior from the immutable embedding contract."""
        return "vector" if self.embedding_model is not None else "keyword"


class MemoryStoreSummary(BaseModel):
    """User-facing immutable store metadata and current runtime readiness."""

    memory_store_id: str
    alias: str
    description: str | None = None
    search_strategy: MemorySearchStrategy
    embedding_model: MemoryEmbeddingModel | None = None
    available: bool
    unavailable_reason: str | None = None
    preferred: bool = False
    created_at: datetime


class SavedConversation(BaseModel):
    """A saved thread available to its owner."""

    thread_id: UUID
    title: str | None = None
    created_at: datetime | None = None


class MemoryMessage(BaseModel):
    """Application representation of one durable conversation message."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str | None = None
    role: str
    content: str
    timestamp: datetime | None = None
    history_enabled: bool = True
    metadata: dict[str, Any] = Field(default_factory=dict)


class MemorySearchResult(BaseModel):
    """Application representation of one bounded Agent Memory result."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str | None = None
    record_type: str | None = None
    content: str
    status: str | None = None


class SavedMemoryRelationship(BaseModel):
    """One relationship between saved memories returned by graph search."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    relationship_id: str
    relation_type: str
    source_memory_id: str
    source_content: str
    target_memory_id: str
    target_content: str


class SavedMemory(BaseModel):
    """A user-owned durable memory exposed to the Client."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    memory_id: str
    memory_type: str
    content: str
    status: str
    timestamp: datetime | None = None
    thread_id: str | None = None
    ttl_days: int | None = None
    relationships: tuple[SavedMemoryRelationship, ...] = ()


class MemoryContext(BaseModel):
    """Bounded, normalized context produced for a model request."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    content: str
    recent_messages: tuple[MemoryMessage, ...] = ()
    results: tuple[MemorySearchResult, ...] = ()
    metadata: dict[str, Any] = Field(default_factory=dict)


def default_memory_store() -> MemoryStoreConfig:
    """Return the built-in model-independent keyword store metadata."""
    return MemoryStoreConfig(
        memory_store_id=DEFAULT_MEMORY_STORE_ID,
        alias="Default memory",
        description="Persistent memory with keyword retrieval",
    )
