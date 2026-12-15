"""Agent Memory managed-schema and runtime-client lifecycle."""

import asyncio
import logging
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import oracledb
from oracleagentmemory.core.dbschemapolicy import SchemaPolicy
from oracleagentmemory.core.dbsearch import SearchStrategy
from oracleagentmemory.core.deepsec.admin import (
    LocalEndUserPrincipal,
    add_deep_data_security_policies,
    grant_agent_memory_policies,
)
from oracleagentmemory.core.deepsec.policies import UserOwnRowsDeepDataSecurityPolicy
from oracleagentmemory.core.embedders.embedder import Embedder
from oracleagentmemory.core.extractors.memoryextractionconfig import (
    MemoryExtractionConfig,
)
from oracleagentmemory.core.oracleagentmemory import OracleAgentMemory
from oracleagentmemory.core.retention import MemoryRetentionConfig

from server.app.core.secrets import reveal
from server.app.core.settings import settings
from server.app.database.config import create_sync_pool
from server.app.database.schemas import DatabaseConfig
from server.app.models.litellm_utils import build_oci_litellm_params
from server.app.models.schemas import ModelConfig
from server.app.oci.schemas import OciProfileConfig

from .capabilities import inspect_vector_capability
from .models import MemoryStoreModelUnavailableError, resolve_store_embedding_model
from .operations import INITIALIZATION_TIMEOUT_SECONDS, run_memory_operation
from .repository import (
    MemoryStorageUsage,
    RetentionReadiness,
    delete_memory_store,
    inspect_memory_storage_usage,
    inspect_retention_readiness,
    list_memory_stores,
    register_memory_store,
)
from .schemas import MemoryStoreConfig, default_memory_store
from .security import MemorySecurityConfig, memory_end_user_name

LOGGER = logging.getLogger(__name__)
_OCI_CUSTOM_ENDPOINT_PREFIX = "ocid1.generativeaiendpoint"
_SHUTDOWN_TIMEOUT_SECONDS = 30.0
_RETENTION = MemoryRetentionConfig(default_ttl_days=None, max_ttl_days=None)
_EXTRACTION = MemoryExtractionConfig(extract_memories=False, memory_extraction_token_limit=8_192)
_END_USER_GRANT_CACHE_SIZE = 256


def _drop_memory_store(pool: oracledb.ConnectionPool, memory_store_id: str) -> None:
    with pool.acquire() as conn, conn.cursor() as cursor:
        cursor.execute(
            """
            BEGIN
                oam_agent_memory_store.drop_memory_store(
                    memory_store_id => :memory_store_id
                );
            END;
            """,
            memory_store_id=memory_store_id,
        )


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
    schema_owner: str | None = None,
) -> OracleAgentMemory:
    strategy = SearchStrategy.VECTOR if store.search_strategy == "vector" else SearchStrategy.KEYWORD
    connection_options = {"schema_owner": schema_owner} if schema_owner else {}
    return OracleAgentMemory(
        connection=pool,
        embedder=embedder,
        memory_extraction_config=_EXTRACTION,
        schema_policy=schema_policy,
        memory_store_id=store.memory_store_id,
        search_strategy=strategy,
        memory_retention_config=_RETENTION,
        **connection_options,
    )


def _protect_store(pool: oracledb.ConnectionPool, owner: str, store_id: str) -> None:
    with pool.acquire() as conn:
        add_deep_data_security_policies(conn, owner, store_id, [UserOwnRowsDeepDataSecurityPolicy()])


def _grant_end_user(pool: oracledb.ConnectionPool, owner: str, store_id: str, user_id: UUID) -> None:
    name = memory_end_user_name(user_id)
    with pool.acquire() as conn, conn.cursor() as cursor:
        cursor.execute(f"CREATE END USER IF NOT EXISTS {oracledb.enquote_name(name)}")
        cursor.execute("SELECT authentication_type FROM sys.dba_end_users WHERE username = :name", name=name)
        if cursor.fetchone() != ("NONE",):
            raise RuntimeError("Agent Memory requires a passwordless database end user")
        grant_agent_memory_policies(
            conn, store_id, owner, [LocalEndUserPrincipal(name)], [UserOwnRowsDeepDataSecurityPolicy()]
        )


class AgentMemoryLifecycle:
    """Own SDK clients and their dedicated synchronous CORE pool."""

    def __init__(
        self,
        metadata_pool: oracledb.AsyncConnectionPool,
        memory_pool: oracledb.ConnectionPool,
        *,
        runtime_pool: oracledb.ConnectionPool | None = None,
        owner: str | None = None,
        security: MemorySecurityConfig | None = None,
    ) -> None:
        self._metadata_pool = metadata_pool
        self._memory_pool = memory_pool
        self._runtime_pool = runtime_pool
        self._owner = owner
        self.security = security
        self._clients: dict[str, OracleAgentMemory] = {}
        self._protected_embedders: dict[str, Embedder | None] = {}
        self._states: dict[str, MemoryStoreRuntimeState] = {}
        self._end_user_grants: OrderedDict[tuple[UUID, str], None] = OrderedDict()
        self._accepting = False
        self._lock = asyncio.Lock()
        self.retention_readiness = RetentionReadiness(True, False)
        self.storage_usage = MemoryStorageUsage(0, 0)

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

    async def get_request_client(self, memory_store_id: str) -> OracleAgentMemory:
        """Open protected clients under the active request's end-user context."""
        if self._runtime_pool is None:
            return self.get_client(memory_store_id)
        if not self._accepting:
            raise RuntimeError("Agent Memory is not accepting work")
        async with self._lock:
            client = self._clients.get(memory_store_id)
            if client is None:
                state = self._states[memory_store_id]
                client = await asyncio.to_thread(
                    _construct_client,
                    self._runtime_pool,
                    state.config,
                    SchemaPolicy.NO_CHECK,
                    self._protected_embedders[memory_store_id],
                    self._owner,
                )
                self._clients[memory_store_id] = client
            return client

    @asynccontextmanager
    async def deletion_client(self, memory_store_id: str):
        """Open a store for identity deletion without requiring its configured model."""
        if not self._accepting:
            raise RuntimeError("Agent Memory is not accepting work")
        existing = self._clients.get(memory_store_id)
        if existing is not None:
            yield existing
            return
        state = self._states.get(memory_store_id)
        if state is None:
            raise RuntimeError("The selected memory store does not exist")
        protected = self._runtime_pool is not None
        pool = self._runtime_pool if protected else self._memory_pool
        if pool is None:
            raise RuntimeError("Agent Memory deletion is unavailable")
        deletion_store = state.config
        deletion_embedder = None
        schema_policy = SchemaPolicy.NO_CHECK if protected else SchemaPolicy.REQUIRE_EXISTING
        if protected:
            deletion_store = state.config.model_copy(update={"embedding_model": None, "embedding_dimension": None})
        elif state.config.embedding_model is not None:
            deletion_embedder = Embedder(
                model=f"{state.config.embedding_model.provider}/{state.config.embedding_model.id}",
                embedding_dimension=state.config.embedding_dimension,
                max_input_tokens=8192,
                trust_env=True,
            )
        client = await asyncio.to_thread(
            _construct_client,
            pool,
            deletion_store,
            schema_policy,
            deletion_embedder,
            self._owner if protected else None,
        )
        try:
            yield client
        finally:
            await client.close_async(timeout=_SHUTDOWN_TIMEOUT_SECONDS)

    async def ensure_end_user(self, user_id: UUID, memory_store_id: str) -> None:
        """Provision the mapped end user and the selected store's own-row grant."""
        if self.security is None or not self._owner or not self._accepting:
            raise RuntimeError("Agent Memory end-user provisioning is unavailable")
        key = (user_id, memory_store_id)
        async with self._lock:
            if key in self._end_user_grants:
                self._end_user_grants.move_to_end(key)
                return
            await asyncio.to_thread(_grant_end_user, self._memory_pool, self._owner, memory_store_id, user_id)
            self._end_user_grants[key] = None
            if len(self._end_user_grants) > _END_USER_GRANT_CACHE_SIZE:
                self._end_user_grants.popitem(last=False)

    async def _prepare_store(
        self,
        store: MemoryStoreConfig,
        model_configs: list[ModelConfig],
        oci_profiles: list[OciProfileConfig],
    ) -> OracleAgentMemory | None:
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
        if self.security is None:
            return administrative

        await administrative.close_async(timeout=_SHUTDOWN_TIMEOUT_SECONDS)
        if not self._owner:
            raise RuntimeError("Agent Memory requires a schema owner")
        await asyncio.to_thread(_protect_store, self._memory_pool, self._owner, store.memory_store_id)
        self._protected_embedders[store.memory_store_id] = embedder
        return None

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
            if client is not None:
                self._clients[default.memory_store_id] = client
            stores.append(default)

        for store in stores:
            if store.memory_store_id in self._clients or store.memory_store_id in self._protected_embedders:
                self._states[store.memory_store_id] = MemoryStoreRuntimeState(store, True)
                continue
            try:
                client = await self._prepare_store(store, model_configs, oci_profiles)
            except MemoryStoreModelUnavailableError as exc:
                self._states[store.memory_store_id] = MemoryStoreRuntimeState(store, False, str(exc))
                LOGGER.warning("Agent Memory store %s is unavailable: %s", store.memory_store_id, exc)
                continue
            if client is not None:
                self._clients[store.memory_store_id] = client
            self._states[store.memory_store_id] = MemoryStoreRuntimeState(store, True)

        if not self._states[default.memory_store_id].available:
            raise RuntimeError("The default Agent Memory store is unavailable")
        async with self._metadata_pool.acquire() as conn:
            self.retention_readiness = await inspect_retention_readiness(conn)
            self.storage_usage = await inspect_memory_storage_usage(conn)
        self._accepting = True
        LOGGER.info(
            "Agent Memory initialized stores=%d purge_job_enabled=%s segment_count=%d allocated_bytes=%d",
            len(self._states),
            self.retention_readiness.physical_purge_available,
            self.storage_usage.segment_count,
            self.storage_usage.bytes_allocated,
        )
        if not self.retention_readiness.physical_purge_available:
            LOGGER.warning("Agent Memory managed purge job is unavailable")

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
                self._protected_embedders.pop(store.memory_store_id, None)
                if client is not None:
                    try:
                        await client.close_async(timeout=_SHUTDOWN_TIMEOUT_SECONDS)
                    except Exception as exc:
                        LOGGER.warning(
                            "Agent Memory store rollback could not close its client; category=%s",
                            type(exc).__name__,
                        )
                try:
                    await asyncio.to_thread(_drop_memory_store, self._memory_pool, store.memory_store_id)
                except Exception as exc:
                    LOGGER.warning(
                        "Agent Memory store rollback could not drop the managed schema; category=%s",
                        type(exc).__name__,
                    )
                raise
            state = MemoryStoreRuntimeState(persisted, True)
            if client is not None:
                self._clients[persisted.memory_store_id] = client
            self._states[persisted.memory_store_id] = state
            return state

    async def delete_store(self, memory_store_id: str) -> None:
        """Drop one non-default store and remove its application metadata."""
        if memory_store_id == default_memory_store().memory_store_id:
            raise ValueError("The default memory store cannot be deleted")
        if not self._accepting:
            raise RuntimeError("Agent Memory is not accepting work")
        async with self._lock:
            state = self._states.get(memory_store_id)
            if state is None:
                raise ValueError("The selected memory store does not exist")
            self._states[memory_store_id] = MemoryStoreRuntimeState(
                state.config,
                False,
                "Memory store deletion is in progress",
            )
            client = self._clients.pop(memory_store_id, None)
            if client is not None:
                await client.close_async(timeout=_SHUTDOWN_TIMEOUT_SECONDS)
            try:
                await asyncio.to_thread(_drop_memory_store, self._memory_pool, memory_store_id)
                async with self._metadata_pool.acquire() as conn:
                    await delete_memory_store(conn, memory_store_id)
            except Exception:
                self._states[memory_store_id] = MemoryStoreRuntimeState(
                    state.config,
                    False,
                    "Memory store deletion did not complete",
                )
                raise
            self._states.pop(memory_store_id, None)
            self._protected_embedders.pop(memory_store_id, None)
            self._end_user_grants = OrderedDict(
                (key, value) for key, value in self._end_user_grants.items() if key[1] != memory_store_id
            )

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
        if self._runtime_pool is not None:
            await asyncio.to_thread(self._runtime_pool.close, True)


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
    security = MemorySecurityConfig.from_settings(settings)
    if security is not None and (
        not core_db.username
        or security.runtime_username.upper() in {core_db.username.upper(), "ADMIN", "SYS", "SYSTEM"}
    ):
        raise ValueError("Agent Memory requires a dedicated runtime account")
    memory_pool = await asyncio.to_thread(create_sync_pool, core_db)
    runtime_pool = None
    try:
        if security is not None:
            runtime_db = core_db.model_copy(
                update={
                    "username": security.runtime_username,
                    "password": security.runtime_password,
                }
            )
            runtime_pool = await asyncio.to_thread(create_sync_pool, runtime_db)
    except BaseException:
        await asyncio.to_thread(memory_pool.close, True)
        raise
    lifecycle = AgentMemoryLifecycle(
        core_db.pool, memory_pool, runtime_pool=runtime_pool, owner=core_db.username, security=security
    )
    try:
        await run_memory_operation(
            "initialization",
            lambda: lifecycle.start(model_configs, oci_profiles),
            timeout=INITIALIZATION_TIMEOUT_SECONDS,
        )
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
