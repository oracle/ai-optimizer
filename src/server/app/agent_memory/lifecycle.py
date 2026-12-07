"""Agent Memory managed-schema and runtime-client lifecycle."""

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

import oracledb
from oracleagentmemory.core.dbschemapolicy import SchemaPolicy  # pyright: ignore[reportMissingImports]
from oracleagentmemory.core.dbsearch import SearchStrategy  # pyright: ignore[reportMissingImports]
from oracleagentmemory.core.embedders.embedder import Embedder  # pyright: ignore[reportMissingImports]
from oracleagentmemory.core.extractors.memoryextractionconfig import (  # pyright: ignore[reportMissingImports]
    MemoryExtractionConfig,
)
from oracleagentmemory.core.oracleagentmemory import OracleAgentMemory  # pyright: ignore[reportMissingImports]
from oracleagentmemory.core.retention import MemoryRetentionConfig  # pyright: ignore[reportMissingImports]

from server.app.core.secrets import reveal
from server.app.database.config import create_sync_pool
from server.app.database.schemas import DatabaseConfig
from server.app.models.litellm_utils import build_oci_litellm_params
from server.app.models.schemas import ModelConfig
from server.app.oci.schemas import OciProfileConfig

from .capabilities import inspect_vector_capability
from .models import MemoryStoreModelUnavailableError, resolve_store_embedding_model
from .repository import RetentionReadiness, inspect_retention_readiness, list_memory_stores, register_memory_store
from .schemas import MemoryStoreConfig, default_memory_store

LOGGER = logging.getLogger(__name__)
_OCI_CUSTOM_ENDPOINT_PREFIX = "ocid1.generativeaiendpoint"
_SHUTDOWN_TIMEOUT_SECONDS = 30.0
_RETENTION = MemoryRetentionConfig(default_ttl_days=None, max_ttl_days=None)
_EXTRACTION = MemoryExtractionConfig(extract_memories=False)


@dataclass(frozen=True)
class MemoryStoreRuntimeState:
    """Runtime availability for one persisted memory-store definition."""

    config: MemoryStoreConfig
    available: bool
    unavailable_reason: str | None = None


def _select_oci_profile(profiles: list[OciProfileConfig]) -> OciProfileConfig | None:
    usable = [profile for profile in profiles if profile.usable]
    return next((profile for profile in usable if profile.auth_profile.casefold() == "default"), None) or (
        usable[0] if usable else None
    )


def build_memory_embedder(
    model: ModelConfig,
    dimension: int,
    oci_profiles: list[OciProfileConfig],
) -> Embedder:
    """Construct the SDK embedder without persisting resolved credentials."""
    provider = (model.provider or "").casefold()
    model_id = model.id or ""
    kwargs: dict[str, Any] = {
        "api_base": model.api_base,
        "api_key": reveal(model.api_key),
        "embedding_dimension": dimension,
        "max_input_tokens": model.max_input_tokens or model.max_chunk_size or 8192,
        "trust_env": True,
    }
    if provider == "oci":
        profile = _select_oci_profile(oci_profiles)
        if profile is None:
            raise MemoryStoreModelUnavailableError("The memory store's OCI embedding profile is unavailable")
        kwargs.update(build_oci_litellm_params(profile))
        if model_id.startswith(_OCI_CUSTOM_ENDPOINT_PREFIX):
            kwargs["oci_serving_mode"] = "DEDICATED"
            kwargs["oci_endpoint_id"] = model_id
    return Embedder(model=f"{provider}/{model_id}", **kwargs)


def _construct_client(
    pool: oracledb.ConnectionPool,
    store: MemoryStoreConfig,
    schema_policy: SchemaPolicy,
    embedder: Embedder | None,
) -> OracleAgentMemory:
    strategy = SearchStrategy.VECTOR if store.search_strategy == "vector" else SearchStrategy.KEYWORD
    return OracleAgentMemory(
        connection=pool,
        embedder=embedder,
        memory_extraction_config=_EXTRACTION,
        schema_policy=schema_policy,
        memory_store_id=store.memory_store_id,
        search_strategy=strategy,
        memory_retention_config=_RETENTION,
    )


class AgentMemoryLifecycle:
    """Own SDK clients and their dedicated synchronous CORE pool."""

    def __init__(
        self,
        metadata_pool: oracledb.AsyncConnectionPool,
        memory_pool: oracledb.ConnectionPool,
    ) -> None:
        self._metadata_pool = metadata_pool
        self._memory_pool = memory_pool
        self._clients: dict[str, OracleAgentMemory] = {}
        self._states: dict[str, MemoryStoreRuntimeState] = {}
        self._accepting = False
        self._lock = asyncio.Lock()
        self.retention_readiness = RetentionReadiness(True, False)

    @property
    def stores(self) -> tuple[MemoryStoreRuntimeState, ...]:
        return tuple(self._states.values())

    @property
    def metadata_pool(self) -> oracledb.AsyncConnectionPool:
        """Return the CORE pool used for application-owned memory metadata."""
        return self._metadata_pool

    def get_client(self, memory_store_id: str) -> OracleAgentMemory:
        if not self._accepting:
            raise RuntimeError("Agent Memory is not accepting work")
        try:
            return self._clients[memory_store_id]
        except KeyError:
            raise RuntimeError("The selected memory store is unavailable") from None

    async def _prepare_store(
        self,
        store: MemoryStoreConfig,
        model_configs: list[ModelConfig],
        oci_profiles: list[OciProfileConfig],
    ) -> OracleAgentMemory:
        embedder = None
        if store.embedding_model is not None:
            async with self._metadata_pool.acquire() as conn:
                capabilities = await inspect_vector_capability(conn)
            if not capabilities.vector_available:
                raise MemoryStoreModelUnavailableError(
                    capabilities.vector_unavailable_reason or "CORE database vector capability is unavailable"
                )
            model = resolve_store_embedding_model(store, model_configs)
            if model is None or store.embedding_dimension is None:
                raise MemoryStoreModelUnavailableError("The memory store's embedding model is unavailable")
            embedder = build_memory_embedder(model, store.embedding_dimension, oci_profiles)

        administrative = await asyncio.to_thread(
            _construct_client,
            self._memory_pool,
            store,
            SchemaPolicy.CREATE_IF_NECESSARY,
            embedder,
        )
        await administrative.close_async(timeout=_SHUTDOWN_TIMEOUT_SECONDS)
        return await asyncio.to_thread(
            _construct_client,
            self._memory_pool,
            store,
            SchemaPolicy.REQUIRE_EXISTING,
            embedder,
        )

    async def start(
        self,
        model_configs: list[ModelConfig],
        oci_profiles: list[OciProfileConfig],
    ) -> None:
        """Initialize managed schemas and open normal runtime clients."""
        async with self._metadata_pool.acquire() as conn:
            stores = await list_memory_stores(conn)

        default = next(
            (store for store in stores if store.memory_store_id == default_memory_store().memory_store_id), None
        )
        if default is None:
            default = default_memory_store()
            client = await self._prepare_store(default, model_configs, oci_profiles)
            async with self._metadata_pool.acquire() as conn:
                default = await register_memory_store(conn, default)
            self._clients[default.memory_store_id] = client
            stores.append(default)

        for store in stores:
            if store.memory_store_id in self._clients:
                self._states[store.memory_store_id] = MemoryStoreRuntimeState(store, True)
                continue
            try:
                client = await self._prepare_store(store, model_configs, oci_profiles)
            except MemoryStoreModelUnavailableError as exc:
                self._states[store.memory_store_id] = MemoryStoreRuntimeState(store, False, str(exc))
                LOGGER.warning("Agent Memory store %s is unavailable: %s", store.memory_store_id, exc)
                continue
            self._clients[store.memory_store_id] = client
            self._states[store.memory_store_id] = MemoryStoreRuntimeState(store, True)

        if default.memory_store_id not in self._clients:
            raise RuntimeError("The default Agent Memory store is unavailable")
        async with self._metadata_pool.acquire() as conn:
            self.retention_readiness = await inspect_retention_readiness(conn)
        self._accepting = True
        LOGGER.info("Agent Memory initialized with %d store(s)", len(self._states))

    async def create_store(
        self,
        store: MemoryStoreConfig,
        model_configs: list[ModelConfig],
        oci_profiles: list[OciProfileConfig],
    ) -> MemoryStoreRuntimeState:
        """Initialize and register a new immutable store definition."""
        if not self._accepting:
            raise RuntimeError("Agent Memory is not accepting work")
        async with self._lock:
            if store.memory_store_id in self._states:
                raise RuntimeError("Memory store already exists")
            client = await self._prepare_store(store, model_configs, oci_profiles)
            try:
                async with self._metadata_pool.acquire() as conn:
                    persisted = await register_memory_store(conn, store)
            except Exception:
                await client.close_async(timeout=_SHUTDOWN_TIMEOUT_SECONDS)
                raise
            state = MemoryStoreRuntimeState(persisted, True)
            self._clients[persisted.memory_store_id] = client
            self._states[persisted.memory_store_id] = state
            return state

    async def close(self) -> None:
        """Stop new work and wait a bounded time for accepted SDK work."""
        self._accepting = False
        clients = tuple(self._clients.values())
        self._clients.clear()
        if clients:
            results = await asyncio.gather(
                *(client.close_async(timeout=_SHUTDOWN_TIMEOUT_SECONDS) for client in clients),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, BaseException):
                    LOGGER.warning("Agent Memory client shutdown did not complete; category=%s", type(result).__name__)
        await asyncio.to_thread(self._memory_pool.close, True)


@dataclass
class _LifecycleState:
    lifecycle: AgentMemoryLifecycle | None = None


_STATE = _LifecycleState()


async def initialize_agent_memory(
    core_db: DatabaseConfig,
    model_configs: list[ModelConfig],
    oci_profiles: list[OciProfileConfig],
) -> AgentMemoryLifecycle:
    """Create the process lifecycle after CORE and model setup are ready."""
    if core_db.pool is None:
        raise RuntimeError("CORE database pool is unavailable")
    memory_pool = await asyncio.to_thread(create_sync_pool, core_db)
    lifecycle = AgentMemoryLifecycle(core_db.pool, memory_pool)
    try:
        await lifecycle.start(model_configs, oci_profiles)
    except Exception:
        await lifecycle.close()
        raise
    _STATE.lifecycle = lifecycle
    return lifecycle


def get_agent_memory_lifecycle() -> AgentMemoryLifecycle:
    if _STATE.lifecycle is None:
        raise RuntimeError("Agent Memory is not initialized")
    return _STATE.lifecycle


async def close_agent_memory() -> None:
    lifecycle, _STATE.lifecycle = _STATE.lifecycle, None
    if lifecycle is not None:
        await lifecycle.close()
