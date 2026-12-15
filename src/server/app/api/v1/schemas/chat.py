"""
Copyright (c) 2024, 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.

Request / response models for chat endpoints — no LangChain dependency.
"""

from typing import Annotated, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, Field, StringConstraints, model_validator

from server.app.agent_memory.schemas import (
    DEFAULT_MEMORY_STORE_ID,
    MAX_CONVERSATION_TITLE_LENGTH,
    MAX_MEMORY_MESSAGE_CHARS,
    MAX_MEMORY_STORE_ID_LENGTH,
    MAX_RECENT_MEMORY_MESSAGES,
    MemorySearchResult,
)
from server.app.models.grading import GradeOutcome
from server.app.models.schemas import ModelIdentity

# ---------------------------------------------------------------------------
# Shared typed models
# ---------------------------------------------------------------------------


class TokenUsage(BaseModel):
    """Token consumption for a single request."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class VsMetadata(BaseModel):
    """Vector search metadata returned with chat responses."""

    documents: list[dict] = []
    searched_tables: Optional[list[str]] = None
    context_input: Optional[str] = None
    grading: Optional[GradeOutcome] = None


class SqlMetadata(BaseModel):
    """SQL execution metadata returned with chat responses."""

    executed_sql: list[str] = []


# ---------------------------------------------------------------------------
# Chat request / response
# ---------------------------------------------------------------------------


MemoryStoreId = Annotated[str, Field(min_length=1, max_length=MAX_MEMORY_STORE_ID_LENGTH)]
MAX_PRIVATE_HISTORY_CHARS = 65_536
MAX_PRIVATE_HISTORY_MESSAGES = MAX_RECENT_MEMORY_MESSAGES + 1


class ChatConversation(BaseModel):
    """The durable thread selected by a chat caller."""

    memory_store_id: MemoryStoreId = DEFAULT_MEMORY_STORE_ID
    thread_id: UUID | None = None


class ConversationRename(BaseModel):
    """A user-supplied name for an existing saved conversation."""

    title: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_CONVERSATION_TITLE_LENGTH)
    ]


class MemoryStoreCreate(BaseModel):
    """Administrator request for a vector-backed memory store."""

    alias: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
    description: Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)] | None = None
    embedding_model: ModelIdentity

    @model_validator(mode="after")
    def _require_embedding_model(self) -> "MemoryStoreCreate":
        if not self.embedding_model.provider or not self.embedding_model.id:
            raise ValueError("Select an embedding model")
        return self


class SavedMemoryCreate(BaseModel):
    """A durable memory supplied deliberately by its owner."""

    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_MEMORY_MESSAGE_CHARS)]
    memory_type: Literal["memory", "guideline", "fact", "preference"] = "memory"
    ttl_days: int | None = Field(default=None, ge=1, le=36_500)
    thread_id: UUID | None = None


class SavedMemoryUpdate(BaseModel):
    """Editable fields on an existing durable memory."""

    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_MEMORY_MESSAGE_CHARS)]
    ttl_days: int | None = Field(default=None, ge=1, le=36_500)


class ChatMessage(BaseModel):
    """A single chat message."""

    role: Annotated[str, StringConstraints(min_length=1, max_length=16)]
    content: Annotated[str, StringConstraints(min_length=1, max_length=MAX_MEMORY_MESSAGE_CHARS)]


class ChatRequest(ChatConversation):
    """Request body for chat completions."""

    model_config = {
        "json_schema_extra": {
            "example": {
                "model": "openai/gpt-5.4-mini",
                "messages": [
                    {"role": "system", "content": "You are a helpful assistant."},
                    {"role": "user", "content": "Summarize the latest sales report."},
                ],
            }
        }
    }

    model: Optional[str] = None
    messages: list[ChatMessage] = Field(min_length=1, max_length=MAX_PRIVATE_HISTORY_MESSAGES)
    persist: bool = True
    use_memories: bool = True

    @model_validator(mode="after")
    def _validate_conversation(self) -> "ChatRequest":
        if sum(len(message.content) for message in self.messages) > MAX_PRIVATE_HISTORY_CHARS:
            raise ValueError("Conversation exceeds the content character limit")
        if self.persist:
            if self.memory_store_id != DEFAULT_MEMORY_STORE_ID and self.thread_id is None:
                raise ValueError("Start a conversation in the selected memory store first")
        else:
            if self.thread_id is not None:
                raise ValueError("A non-persistent conversation cannot select a memory thread")
            if not self.use_memories and self.memory_store_id != DEFAULT_MEMORY_STORE_ID:
                raise ValueError("A conversation that does not use memories cannot select a memory store")
            if len(self.messages) % 2 != 1 or any(
                message.role != ("assistant" if index % 2 else "user") or not message.content.strip()
                for index, message in enumerate(self.messages)
            ):
                raise ValueError("Supply complete user and assistant pairs followed by the current user message")
        return self


class ChatResponse(BaseModel):
    """Response from a chat completion."""

    role: str
    content: str
    route: Optional[str] = None
    vs_metadata: Optional[VsMetadata] = None
    sql_metadata: Optional[SqlMetadata] = None
    token_usage: Optional[TokenUsage] = None
    persisted: bool = False
    memory_degraded: bool = False
    memory_failure: Literal["retrieval", "persistence"] | None = None
    memory_retryable: bool = False
    memory_turn_id: UUID | None = None
    memory_context: list[MemorySearchResult] = []


# ---------------------------------------------------------------------------
# SSE streaming event models
# ---------------------------------------------------------------------------


class StreamChunkEvent(BaseModel):
    """SSE chunk event."""

    type: Literal["stream"] = "stream"
    content: str


class StreamStatusEvent(BaseModel):
    """SSE status event."""

    type: Literal["status"] = "status"
    content: str


class StreamErrorEvent(BaseModel):
    """SSE error event."""

    type: Literal["error"] = "error"
    content: str
    code: str | None = None


class StreamCompletionEvent(BaseModel):
    """SSE completion event."""

    type: Literal["completion"] = "completion"
    content: str
    complete: bool = False
    route: Optional[str] = None
    vs_metadata: Optional[VsMetadata] = None
    sql_metadata: Optional[SqlMetadata] = None
    token_usage: Optional[TokenUsage] = None
    persisted: bool = False
    memory_degraded: bool = False
    memory_failure: Literal["retrieval", "persistence"] | None = None
    memory_retryable: bool = False
    memory_turn_id: UUID | None = None
    memory_context: list[MemorySearchResult] = []


# ---------------------------------------------------------------------------
# Chat history
# ---------------------------------------------------------------------------


class MessageResponse(BaseModel):
    """Simple message response."""

    message: str


class ChatHistoryResponse(BaseModel):
    """Response for chat history endpoints."""

    client: str
    messages: list[dict] = []
    cleared: Optional[bool] = None
    memory_store_id: str = DEFAULT_MEMORY_STORE_ID
    thread_id: str | None = None
