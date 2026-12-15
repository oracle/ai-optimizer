from collections.abc import Sequence
from typing import Any

from oracleagentmemory.apis.message import Message
from oracleagentmemory.apis.ttl import TimeToLiveAnchor
from oracleagentmemory.core.dbschemapolicy import SchemaPolicy
from oracleagentmemory.core.dbsearch import SearchStrategy
from oracleagentmemory.core.embedders.embedder import Embedder
from oracleagentmemory.core.extractors.memoryextractionconfig import MemoryExtractionConfig
from oracleagentmemory.core.retention import MemoryRetentionConfig

class _Thread:
    user_id: str
    agent_id: str
    metadata: dict[str, Any] | None

    async def get_messages_async(
        self,
        start: int | None = ...,
        end: int | None = ...,
        include_image_bytes: bool = ...,
        limit: int | None = ...,
    ) -> list[Message]: ...
    async def get_message_async(self, message_id: str, *, included_image_ids: list[str] = ...) -> Message: ...
    async def add_messages_async(
        self,
        messages: Sequence[Message],
        metadata: dict[str, Any] | None | list[dict[str, Any] | None] = ...,
        **store_kwargs: Any,
    ) -> list[str]: ...

class _ThreadRecord:
    thread_id: str | None
    user_id: str | None
    agent_id: str | None
    timestamp: str | None
    metadata: dict[str, Any] | None

class OracleAgentMemory:
    def __init__(
        self,
        *,
        connection: object,
        embedder: Embedder | None,
        memory_extraction_config: MemoryExtractionConfig,
        schema_policy: SchemaPolicy,
        memory_store_id: str,
        search_strategy: SearchStrategy,
        memory_retention_config: MemoryRetentionConfig,
        schema_owner: str = ...,
    ) -> None: ...
    async def close_async(self, timeout: float | None = ...) -> None: ...
    async def wait_for_memory_extraction_async(self, timeout: float | None = ...) -> None: ...
    async def get_thread_async(self, thread_id: str) -> _Thread: ...
    async def list_threads_async(
        self, user_id: str, agent_id: str, *, limit: int | None = ...
    ) -> list[_ThreadRecord]: ...
    async def update_thread_async(self, thread_id: str, *, metadata: dict[str, Any]) -> _Thread: ...
    async def create_thread_async(
        self,
        *,
        thread_id: str,
        user_id: str,
        agent_id: str,
        **kwargs: Any,
    ) -> _Thread: ...
    async def search_async(
        self,
        query: str,
        *,
        user_id: str | None = ...,
        agent_id: str | None = ...,
        thread_id: str | None = ...,
        exact_user_match: bool = ...,
        exact_agent_match: bool = ...,
        exact_thread_match: bool = ...,
        max_results: int = ...,
        token_budget: int = ...,
        record_types: list[str] = ...,
        num_hops: int = ...,
        max_linked_results: int = ...,
        include_invalid_results: bool = ...,
    ) -> list[Any]: ...
    async def list_memories_async(
        self,
        user_id: str | None = ...,
        agent_id: str | None = ...,
        thread_id: str | None = ...,
        metadata_filter: dict[str, Any] | None = ...,
        limit: int | None = ...,
        metadata_filter_syntax: str = ...,
    ) -> list[Any]: ...
    async def add_memory_async(
        self,
        content: str,
        *,
        memory_type: str = ...,
        user_id: str = ...,
        agent_id: str = ...,
        thread_id: str = ...,
        memory_id: str = ...,
        metadata: dict[str, Any] | None = ...,
        timestamp: str | None = ...,
        ttl_days: int | None = ...,
        ttl_anchor: TimeToLiveAnchor = ...,
        **store_kwargs: Any,
    ) -> str: ...
    async def update_memory_async(
        self,
        memory_id: str,
        content: str = ...,
        metadata: dict[str, Any] | None = ...,
        ttl_days: int | None = ...,
        ttl_anchor: TimeToLiveAnchor = ...,
        **kwargs: Any,
    ) -> str: ...
    async def delete_memory_async(self, memory_id: str) -> int: ...
    async def delete_thread_async(self, thread_id: str) -> int: ...
    async def delete_user_async(self, user_id: str, cascade: bool = ...) -> int: ...
