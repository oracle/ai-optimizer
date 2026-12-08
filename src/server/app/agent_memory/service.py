"""Authenticated application adapter for Oracle AI Agent Memory."""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, NoReturn
from uuid import UUID, uuid5

import oracledb
from oracleagentmemory.apis.message import ImageContent, Message, TextContent
from oracleagentmemory.core.contextcard import OracleContextCard
from oracleagentmemory.core.deepsec.context import (
    OracleMemoryEndUserSecurityContext,
)
from oracleagentmemory.core.oracleagentmemory import OracleAgentMemory

from server.app.auth.models import AuthContext
from server.app.core.settings import settings
from server.app.models.schemas import ModelIdentity

from .lifecycle import AgentMemoryLifecycle, MemoryStoreRuntimeState, get_agent_memory_lifecycle
from .repository import (
    ActiveMemoryThread,
    delete_active_threads_for_user,
    get_or_create_active_thread,
    rotate_active_thread,
)
from .schemas import (
    DEFAULT_MEMORY_STORE_ID,
    MemoryContext,
    MemoryEmbeddingModel,
    MemoryMessage,
    MemorySearchResult,
    MemoryStoreConfig,
)
from .security import MemorySecurityContextResolver, memory_end_user_name

AGENT_ID = "AI_OPTIMIZER"
_TURN_ID_NAMESPACE = UUID("1694e15c-ab7c-44c7-936a-7b819bd3bb18")
_CONTEXT_MAX_RESULTS = 5
_CONTEXT_TOKEN_BUDGET = 2_000
_LONG_TERM_RECORD_TYPES = ["memory", "guideline", "fact", "preference"]

SecurityContextResolver = Callable[[AuthContext], Awaitable[Any | None]]


class AgentMemoryError(RuntimeError):
    """Stable base error for application Agent Memory operations."""


class AgentMemoryUnavailableError(AgentMemoryError):
    """Raised when the required memory service cannot complete an operation."""


class AgentMemoryConfigurationError(AgentMemoryError):
    """Raised when a requested memory operation has invalid configuration."""


class AgentMemoryForbiddenError(AgentMemoryError):
    """Raised when an operation is outside the authenticated memory scope."""


class AgentMemoryDeletionError(AgentMemoryError):
    """Raised when an authenticated deletion cannot be completed."""


@dataclass(frozen=True, init=False)
class MemoryScope:
    """Server-created scope for one authenticated user's active memory thread."""

    user_id: UUID
    memory_user_id: str
    agent_id: str
    memory_store_id: str
    active_thread: ActiveMemoryThread
    service_seal: object = field(repr=False, compare=False)
    end_user_security_context: Any | None = field(repr=False, compare=False)

    def __init__(self) -> None:
        raise TypeError("MemoryScope instances are created by AgentMemoryService")

    @classmethod
    def create(
        cls,
        *,
        user_id: UUID,
        memory_store_id: str,
        active_thread: ActiveMemoryThread,
        seal: object,
        end_user_security_context: Any | None,
        memory_user_id: str | None = None,
    ) -> "MemoryScope":
        scope = object.__new__(cls)
        object.__setattr__(scope, "user_id", user_id)
        object.__setattr__(scope, "memory_user_id", memory_user_id if memory_user_id is not None else str(user_id))
        object.__setattr__(scope, "agent_id", AGENT_ID)
        object.__setattr__(scope, "memory_store_id", memory_store_id)
        object.__setattr__(scope, "active_thread", active_thread)
        object.__setattr__(scope, "service_seal", seal)
        object.__setattr__(scope, "end_user_security_context", end_user_security_context)
        return scope


def _database_error_code(exc: oracledb.DatabaseError) -> int | None:
    return getattr(exc.args[0], "code", None) if exc.args else None


def _text_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for item in content if isinstance(content, Sequence) else ():
        if isinstance(item, TextContent):
            parts.append(item.text)
        elif isinstance(item, ImageContent) and item.description:
            parts.append(item.description)
    return "\n".join(parts)


def _timestamp(value: str | datetime | None) -> datetime | None:
    if value is None or isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _message_model(message: Any) -> MemoryMessage:
    return MemoryMessage(
        id=getattr(message, "id", None),
        role=str(getattr(message, "role", "")),
        content=_text_content(getattr(message, "content", "")),
        timestamp=_timestamp(getattr(message, "timestamp", None)),
    )


def _search_result_model(result: Any) -> MemorySearchResult:
    record = getattr(result, "record", None)
    status = getattr(result, "status", None)
    return MemorySearchResult(
        id=getattr(result, "id", None),
        record_type=getattr(record, "record_type", None),
        content=str(getattr(result, "content", "") or ""),
        status=getattr(status, "value", None) or (str(status) if status is not None else None),
    )


class AgentMemoryService:
    """Bind Agent Memory operations to identities established by authentication."""

    def __init__(
        self,
        lifecycle: AgentMemoryLifecycle,
        *,
        own_row_policy_enabled: bool = False,
        security_context_resolver: SecurityContextResolver | None = None,
    ) -> None:
        self._lifecycle = lifecycle
        self._own_row_policy_enabled = own_row_policy_enabled
        self._security_context_resolver = security_context_resolver
        self._scope_seal = object()

    def _require_scope(self, scope: MemoryScope) -> None:
        if not isinstance(scope, MemoryScope) or getattr(scope, "service_seal", None) is not self._scope_seal:
            raise AgentMemoryForbiddenError("The Agent Memory scope is invalid")
        if scope.agent_id != AGENT_ID or scope.active_thread.user_id != scope.user_id:
            raise AgentMemoryForbiddenError("The Agent Memory scope is invalid")
        if scope.active_thread.memory_store_id != scope.memory_store_id:
            raise AgentMemoryForbiddenError("The Agent Memory scope is invalid")

    @asynccontextmanager
    async def _operation(self, scope: MemoryScope):
        self._require_scope(scope)
        if self._own_row_policy_enabled:
            if scope.end_user_security_context is None:
                raise AgentMemoryForbiddenError("A database end-user security context is required")
            async with OracleMemoryEndUserSecurityContext(scope.end_user_security_context):
                yield
        else:
            yield

    @staticmethod
    def _raise_stable(exc: BaseException, *, deletion: bool = False) -> NoReturn:
        if isinstance(exc, AgentMemoryError):
            raise exc
        if isinstance(exc, (ValueError, TypeError, KeyError)):
            raise AgentMemoryConfigurationError("The Agent Memory operation is invalid") from None
        if isinstance(exc, oracledb.DatabaseError) and _database_error_code(exc) in {1031, 28115, 28239}:
            if deletion:
                raise AgentMemoryDeletionError("The requested memory could not be deleted") from None
            raise AgentMemoryForbiddenError("The Agent Memory operation is not permitted") from None
        if deletion:
            raise AgentMemoryDeletionError("The requested memory could not be deleted") from None
        raise AgentMemoryUnavailableError("Agent Memory is unavailable") from None

    async def _client(self, scope: MemoryScope) -> OracleAgentMemory:
        self._require_scope(scope)
        return await self._store_client(scope.memory_store_id)

    async def _store_client(self, store_id: str) -> OracleAgentMemory:
        try:
            if self._own_row_policy_enabled:
                return await self._lifecycle.get_request_client(store_id)
            return self._lifecycle.get_client(store_id)
        except Exception as exc:
            self._raise_stable(exc)

    async def _thread(self, scope: MemoryScope):
        client = await self._client(scope)
        try:
            thread = await client.get_thread_async(scope.active_thread.thread_id)
        except KeyError:
            try:
                thread = await client.create_thread_async(
                    thread_id=scope.active_thread.thread_id,
                    user_id=scope.memory_user_id,
                    agent_id=scope.agent_id,
                )
            except Exception:
                try:
                    thread = await client.get_thread_async(scope.active_thread.thread_id)
                except Exception as exc:
                    self._raise_stable(exc)
        except Exception as exc:
            self._raise_stable(exc)
        if str(thread.user_id) != scope.memory_user_id or thread.agent_id != scope.agent_id:
            raise AgentMemoryForbiddenError("The Agent Memory thread is outside the authenticated scope")
        return thread

    async def resolve_scope(
        self,
        context: AuthContext,
        memory_store_id: str = DEFAULT_MEMORY_STORE_ID,
    ) -> MemoryScope:
        """Resolve a server-owned scope from the verified authentication context."""
        state = next((item for item in self._lifecycle.stores if item.config.memory_store_id == memory_store_id), None)
        if state is None or not state.available:
            raise AgentMemoryConfigurationError("The selected memory store is unavailable")
        end_user_context = None
        if self._security_context_resolver is not None:
            try:
                end_user_context = await self._security_context_resolver(context)
            except Exception as exc:
                self._raise_stable(exc)
        if self._own_row_policy_enabled and end_user_context is None:
            raise AgentMemoryForbiddenError("A database end-user security context is required")
        try:
            if self._own_row_policy_enabled:
                await self._lifecycle.ensure_end_user(context.principal.user_id, memory_store_id)
            async with self._lifecycle.metadata_pool.acquire() as conn:
                active = await get_or_create_active_thread(conn, context.principal.user_id, memory_store_id)
        except Exception as exc:
            self._raise_stable(exc)
        scope = MemoryScope.create(
            user_id=context.principal.user_id,
            memory_store_id=memory_store_id,
            active_thread=active,
            seal=self._scope_seal,
            end_user_security_context=end_user_context,
            memory_user_id=memory_end_user_name(context.principal.user_id) if self._own_row_policy_enabled else None,
        )
        async with self._operation(scope):
            await self._thread(scope)
        return scope

    def list_compatible_stores(self, context: AuthContext) -> tuple[MemoryStoreRuntimeState, ...]:
        """Return stores usable by the authenticated application user."""
        del context
        return tuple(state for state in self._lifecycle.stores if state.available)

    async def create_store(
        self,
        context: AuthContext,
        *,
        alias: str,
        description: str | None = None,
        embedding_model: ModelIdentity | None = None,
        embedding_dimension: int | None = None,
    ) -> MemoryStoreRuntimeState:
        """Create one immutable store on behalf of an authenticated administrator."""
        if "admin" not in context.principal.roles:
            raise AgentMemoryForbiddenError("Administrator access is required")
        model = None
        if embedding_model is not None:
            model = MemoryEmbeddingModel.model_validate(embedding_model.model_dump())
        store = MemoryStoreConfig(
            alias=alias,
            description=description,
            embedding_model=model,
            embedding_dimension=embedding_dimension,
            created_by=context.principal.user_id,
        )
        try:
            return await self._lifecycle.create_store(store, settings.model_configs, settings.oci_configs)
        except Exception as exc:
            self._raise_stable(exc)

    async def load_visible_history(self, scope: MemoryScope) -> tuple[MemoryMessage, ...]:
        """Load the authenticated user's current durable conversation in order."""
        try:
            async with self._operation(scope):
                messages = await (await self._thread(scope)).get_messages_async(start=0, end=None)
            return tuple(_message_model(message) for message in messages)
        except Exception as exc:
            self._raise_stable(exc)

    async def build_bounded_context(self, scope: MemoryScope, query: str) -> MemoryContext:
        """Retrieve bounded cross-thread memory within the exact user and agent scope."""
        if not query.strip():
            return MemoryContext(content="")
        try:
            async with self._operation(scope):
                results = await (await self._client(scope)).search_async(
                    query,
                    user_id=scope.memory_user_id,
                    agent_id=scope.agent_id,
                    thread_id=None,
                    exact_user_match=True,
                    exact_agent_match=True,
                    exact_thread_match=False,
                    record_types=_LONG_TERM_RECORD_TYPES,
                    max_results=_CONTEXT_MAX_RESULTS,
                    token_budget=_CONTEXT_TOKEN_BUDGET,
                    include_invalid_results=False,
                )
            normalized = tuple(_search_result_model(result) for result in results)
            content = OracleContextCard(summary="", relevant_results=results).content
            return MemoryContext(
                content=content,
                results=normalized,
                metadata={"untrusted": True, "source": "agent_memory"},
            )
        except Exception as exc:
            self._raise_stable(exc)

    async def append_completed_turn(
        self,
        scope: MemoryScope,
        *,
        turn_id: UUID,
        user_content: str,
        assistant_content: str,
    ) -> tuple[str, str]:
        """Append one successful user/assistant pair with deterministic identifiers."""
        user_message_id = str(uuid5(_TURN_ID_NAMESPACE, f"{scope.active_thread.thread_id}:{turn_id}:user"))
        assistant_message_id = str(uuid5(_TURN_ID_NAMESPACE, f"{scope.active_thread.thread_id}:{turn_id}:assistant"))
        expected = {
            user_message_id: ("user", user_content),
            assistant_message_id: ("assistant", assistant_content),
        }

        async def already_written(thread: Any) -> bool:
            found = {}
            for message_id in expected:
                try:
                    message = await thread.get_message_async(message_id)
                except KeyError:
                    continue
                found[message_id] = (message.role, _text_content(message.content))
            if not found:
                return False
            if found != expected:
                raise AgentMemoryConfigurationError("A completed turn conflicts with stored messages")
            return True

        try:
            async with self._operation(scope):
                thread = await self._thread(scope)
                if await already_written(thread):
                    return user_message_id, assistant_message_id
                try:
                    await thread.add_messages_async(
                        [
                            Message(role="user", content=user_content, id=user_message_id),
                            Message(role="assistant", content=assistant_content, id=assistant_message_id),
                        ]
                    )
                except Exception:
                    if not await already_written(thread):
                        raise
            return user_message_id, assistant_message_id
        except Exception as exc:
            self._raise_stable(exc)

    async def rotate_thread(
        self,
        scope: MemoryScope,
        memory_store_id: str | None = None,
    ) -> MemoryScope:
        """Atomically select a fresh active thread in the requested compatible store."""
        self._require_scope(scope)
        target_store = memory_store_id or scope.memory_store_id
        if target_store != scope.memory_store_id:
            raise AgentMemoryConfigurationError("Changing memory stores requires a newly resolved scope")
        try:
            async with self._lifecycle.metadata_pool.acquire() as conn:
                active = await rotate_active_thread(
                    conn,
                    scope.user_id,
                    target_store,
                    expected_version=scope.active_thread.version,
                )
            rotated = MemoryScope.create(
                user_id=scope.user_id,
                memory_store_id=target_store,
                active_thread=active,
                seal=self._scope_seal,
                end_user_security_context=scope.end_user_security_context,
                memory_user_id=scope.memory_user_id,
            )
            async with self._operation(rotated):
                await self._thread(rotated)
            return rotated
        except Exception as exc:
            self._raise_stable(exc)

    async def delete_thread(self, scope: MemoryScope) -> MemoryScope:
        """Forget the current thread and make a fresh thread active."""
        self._require_scope(scope)
        old_thread_id = scope.active_thread.thread_id
        try:
            rotated = await self.rotate_thread(scope)
            async with self._operation(scope):
                deleted = await (await self._client(scope)).delete_thread_async(old_thread_id)
            if deleted < 1:
                raise AgentMemoryDeletionError("The requested memory could not be deleted")
            return rotated
        except Exception as exc:
            self._raise_stable(exc, deletion=True)

    async def delete_user_data(self, scope: MemoryScope) -> None:
        """Delete the authenticated user's Agent Memory data from every store."""
        self._require_scope(scope)

        async def delete_from_store(store_id: str) -> None:
            client = await self._store_client(store_id)
            await client.delete_user_async(scope.memory_user_id, cascade=True)

        try:
            store_ids = [state.config.memory_store_id for state in self._lifecycle.stores if state.available]
            if self._own_row_policy_enabled:
                for store_id in store_ids:
                    await self._lifecycle.ensure_end_user(scope.user_id, store_id)
            async with self._operation(scope):
                await asyncio.gather(*(delete_from_store(store_id) for store_id in store_ids))
            async with self._lifecycle.metadata_pool.acquire() as conn:
                await delete_active_threads_for_user(conn, scope.user_id)
        except Exception as exc:
            self._raise_stable(exc, deletion=True)


def get_agent_memory_service() -> AgentMemoryService:
    """Return the process-wide adapter bound to the current lifecycle."""
    lifecycle = get_agent_memory_lifecycle()
    service = getattr(lifecycle, "_application_service", None)
    if service is None:
        security = lifecycle.security
        service = AgentMemoryService(
            lifecycle,
            own_row_policy_enabled=security is not None,
            security_context_resolver=MemorySecurityContextResolver(security) if security is not None else None,
        )
        setattr(lifecycle, "_application_service", service)
    return service
