"""Authenticated application adapter for Oracle AI Agent Memory."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from time import monotonic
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
from server.app.models.litellm_utils import get_client_embed
from server.app.models.schemas import ModelIdentity

from .lifecycle import AgentMemoryLifecycle, MemoryStoreRuntimeState, _select_oci_profile, get_agent_memory_lifecycle
from .models import MemoryStoreModelUnavailableError, resolve_store_embedding_model
from .operations import (
    EXTRACTION_WAIT_TIMEOUT_SECONDS,
    record_memory_failure,
    record_memory_measurement,
    run_memory_operation,
)
from .repository import (
    ActiveMemoryThread,
    ActiveThreadConflictError,
    MemoryStoreMetadataConflictError,
    PendingMemoryTurn,
    delete_pending_turn,
    delete_pending_turns_for_thread,
    delete_user_memory_state,
    get_last_active_memory_store,
    get_or_create_active_thread,
    list_pending_turns,
    lock_active_thread,
    lock_user_memory_state,
    mark_pending_turn_attempt,
    rotate_active_thread,
    save_pending_turn,
)
from .schemas import (
    DEFAULT_MEMORY_STORE_ID,
    MAX_CONVERSATION_TITLE_LENGTH,
    MAX_MEMORY_MESSAGE_CHARS,
    MAX_RECENT_MEMORY_MESSAGES,
    MAX_SAVED_CONVERSATIONS,
    MemoryContext,
    MemoryEmbeddingModel,
    MemoryMessage,
    MemorySearchResult,
    MemoryStoreConfig,
    MemoryStoreSummary,
    SavedConversation,
)
from .security import MemorySecurityContextResolver, memory_end_user_name

AGENT_ID = "AI_OPTIMIZER"
LOGGER = logging.getLogger(__name__)
_TURN_ID_NAMESPACE = UUID("1694e15c-ab7c-44c7-936a-7b819bd3bb18")
_CONTEXT_MAX_RESULTS = 5
_CONTEXT_TOKEN_BUDGET = 2_000
_CONTEXT_QUERY_MAX_CHARS = 16_384
_LONG_TERM_RECORD_TYPES = ["memory", "guideline", "fact", "preference"]
_TITLE_KEY = "aio_conversation_title"

SecurityContextResolver = Callable[[AuthContext], Awaitable[Any | None]]


class AgentMemoryError(RuntimeError):
    """Stable base error for application Agent Memory operations."""


class AgentMemoryUnavailableError(AgentMemoryError):
    """Raised when the required memory service cannot complete an operation."""


class AgentMemoryConfigurationError(AgentMemoryError):
    """Raised when a requested memory operation has invalid configuration."""


class AgentMemoryForbiddenError(AgentMemoryError):
    """Raised when an operation is outside the authenticated memory scope."""


class AgentMemoryConflictError(AgentMemoryError):
    """Raised when a conversation changed while a turn was in progress."""


class AgentMemoryConversationNotFoundError(AgentMemoryError):
    """Raised when the requested thread is unavailable to the authenticated user."""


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


def _message_model(message: Message) -> MemoryMessage:
    metadata = (getattr(message, "metadata", None) or {}).copy()
    return MemoryMessage(
        id=getattr(message, "id", None),
        role=str(getattr(message, "role", "")),
        content=_text_content(getattr(message, "content", "")),
        timestamp=_timestamp(message.timestamp),
        history_enabled=metadata.pop("history_enabled", True) is not False,
        metadata=metadata,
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


def _require_bounded_message(content: str) -> None:
    if not content.strip() or len(content) > MAX_MEMORY_MESSAGE_CHARS:
        raise AgentMemoryConfigurationError("The memory message exceeds the supported size")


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
        async with self._end_user_operation(scope.end_user_security_context):
            yield

    @asynccontextmanager
    async def _end_user_operation(self, security_context: Any | None):
        if self._own_row_policy_enabled:
            if security_context is None:
                raise AgentMemoryForbiddenError("A database end-user security context is required")
            async with OracleMemoryEndUserSecurityContext(security_context):
                yield
        else:
            yield

    @staticmethod
    def _raise_stable(exc: BaseException, *, deletion: bool = False) -> NoReturn:
        if isinstance(exc, AgentMemoryError):
            raise exc
        if isinstance(exc, MemoryStoreModelUnavailableError):
            raise AgentMemoryConfigurationError(str(exc)) from None
        if isinstance(exc, ActiveThreadConflictError):
            raise AgentMemoryConflictError("Conversation changed. Retry with current history.") from None
        if isinstance(exc, MemoryStoreMetadataConflictError):
            raise AgentMemoryConflictError("A memory store with that name already exists") from None
        if isinstance(exc, (ValueError, TypeError, KeyError)):
            raise AgentMemoryConfigurationError("The Agent Memory operation is invalid") from None
        if isinstance(exc, oracledb.DatabaseError) and _database_error_code(exc) in {1031, 28115, 28239}:
            if deletion:
                raise AgentMemoryDeletionError("The requested memory could not be deleted") from None
            raise AgentMemoryForbiddenError("The Agent Memory operation is not permitted") from None
        if deletion:
            raise AgentMemoryDeletionError("The requested memory could not be deleted") from None
        LOGGER.exception("Agent Memory operation did not complete; category=%s", type(exc).__name__, exc_info=exc)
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

    async def _thread(self, scope: MemoryScope, *, ensure_exists: bool = False):
        client = await self._client(scope)
        try:
            thread = await client.get_thread_async(scope.active_thread.thread_id)
        except KeyError:
            if not ensure_exists:
                raise AgentMemoryConversationNotFoundError("Conversation is no longer available") from None
            try:
                async with self._lifecycle.metadata_pool.acquire() as conn:
                    await lock_active_thread(conn, scope.active_thread)
                    try:
                        thread = await client.create_thread_async(
                            thread_id=scope.active_thread.thread_id,
                            user_id=scope.memory_user_id,
                            agent_id=scope.agent_id,
                        )
                    except Exception:
                        thread = await client.get_thread_async(scope.active_thread.thread_id)
            except Exception as exc:
                self._raise_stable(exc)
        except Exception as exc:
            self._raise_stable(exc)
        if str(thread.user_id) != scope.memory_user_id or thread.agent_id != scope.agent_id:
            raise AgentMemoryForbiddenError("The Agent Memory thread is outside the authenticated scope")
        return thread

    def _memory_user_id(self, user_id: UUID) -> str:
        return memory_end_user_name(user_id) if self._own_row_policy_enabled else str(user_id)

    async def _resolve_store_security(self, context: AuthContext, memory_store_id: str) -> Any | None:
        state = next((item for item in self._lifecycle.stores if item.config.memory_store_id == memory_store_id), None)
        if state is None:
            raise AgentMemoryConfigurationError("The selected memory store does not exist")
        if not state.available:
            raise AgentMemoryUnavailableError("The selected memory store is unavailable")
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
        except Exception as exc:
            self._raise_stable(exc)
        return end_user_context

    async def resolve_scope(
        self,
        context: AuthContext,
        memory_store_id: str = DEFAULT_MEMORY_STORE_ID,
    ) -> MemoryScope:
        """Resolve a server-owned scope from the verified authentication context."""
        end_user_context = await self._resolve_store_security(context, memory_store_id)
        try:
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
            memory_user_id=self._memory_user_id(context.principal.user_id),
        )
        async with self._operation(scope):
            await run_memory_operation("history_read", lambda: self._thread(scope, ensure_exists=True))
        return scope

    async def list_stores(self, context: AuthContext) -> tuple[MemoryStoreSummary, ...]:
        """Return visible stores, including unavailable immutable definitions."""
        try:
            async with self._lifecycle.metadata_pool.acquire() as conn:
                preferred_store_id = await get_last_active_memory_store(conn, context.principal.user_id)
        except Exception as exc:
            self._raise_stable(exc)
        return tuple(
            MemoryStoreSummary(
                **state.config.model_dump(),
                available=state.available,
                unavailable_reason=state.unavailable_reason,
                preferred=state.available and state.config.memory_store_id == preferred_store_id,
            )
            for state in self._lifecycle.stores
        )

    def list_compatible_stores(self, context: AuthContext) -> tuple[MemoryStoreRuntimeState, ...]:
        """Return stores currently usable by the authenticated application user."""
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
        if embedding_model is None:
            raise AgentMemoryConfigurationError("An embedding model is required")
        model = MemoryEmbeddingModel.model_validate(embedding_model.model_dump())
        if embedding_dimension is None:
            probe_store = MemoryStoreConfig(
                alias=alias,
                description=description,
                embedding_model=model,
                embedding_dimension=1,
                created_by=context.principal.user_id,
            )
            try:
                configured = resolve_store_embedding_model(probe_store, settings.model_configs)
                if configured is None:
                    raise AgentMemoryConfigurationError("The selected embedding model is unavailable")
                profile = _select_oci_profile(settings.oci_configs)
                vector = await asyncio.wait_for(
                    get_client_embed(model, profile).aembed_query("AI Optimizer memory store setup"),
                    timeout=30,
                )
                embedding_dimension = len(vector)
                if embedding_dimension < 1:
                    raise AgentMemoryConfigurationError("The selected embedding model returned no dimensions")
            except AgentMemoryError:
                raise
            except Exception as exc:
                LOGGER.exception(
                    "Embedding model probe did not complete; provider=%s model=%s category=%s",
                    model.provider,
                    model.id,
                    type(exc).__name__,
                    exc_info=exc,
                )
                raise AgentMemoryConfigurationError(
                    "The selected embedding model could not generate embeddings"
                ) from None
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

                async def load_messages():
                    return await (await self._thread(scope)).get_messages_async(limit=None)

                messages = await run_memory_operation("history_read", load_messages)
            return tuple(_message_model(message) for message in messages)
        except Exception as exc:
            self._raise_stable(exc)

    async def list_conversations(self, context: AuthContext, memory_store_id: str) -> list[SavedConversation]:
        """List the user's saved threads without creating or changing the active thread."""
        end_user_context = await self._resolve_store_security(context, memory_store_id)
        memory_user_id = self._memory_user_id(context.principal.user_id)
        try:
            async with self._end_user_operation(end_user_context):

                async def load_conversations():
                    client = await self._store_client(memory_store_id)
                    return await client.list_threads_async(
                        user_id=memory_user_id,
                        agent_id=AGENT_ID,
                        limit=MAX_SAVED_CONVERSATIONS,
                    )

                records = await run_memory_operation(
                    "conversation_list",
                    load_conversations,
                )
            conversations = []
            for record in records:
                if record.user_id != memory_user_id or record.agent_id != AGENT_ID or not record.thread_id:
                    continue
                try:
                    thread_id = UUID(record.thread_id)
                except ValueError:
                    continue
                title = (record.metadata or {}).get(_TITLE_KEY)
                conversations.append(
                    SavedConversation(
                        thread_id=thread_id,
                        title=title if isinstance(title, str) else None,
                        created_at=_timestamp(record.timestamp),
                    )
                )
            return conversations
        except Exception as exc:
            self._raise_stable(exc)

    async def _saved_thread(self, scope: MemoryScope, thread_id: str):
        """Load an existing thread and verify the owner without creating any records."""
        try:
            thread = await (await self._client(scope)).get_thread_async(thread_id)
        except KeyError:
            raise AgentMemoryConversationNotFoundError("Conversation is no longer available") from None
        if str(thread.user_id) != scope.memory_user_id or thread.agent_id != scope.agent_id:
            raise AgentMemoryConversationNotFoundError("Conversation is no longer available")
        return thread

    async def set_conversation_title(
        self, scope: MemoryScope, thread_id: UUID, title: str, *, only_if_untitled: bool = False
    ) -> None:
        """Save a title on the existing thread without replacing a user's rename."""
        title = title.strip()
        if not title or len(title) > MAX_CONVERSATION_TITLE_LENGTH:
            raise AgentMemoryConfigurationError("Invalid conversation name")
        try:
            self._require_scope(scope)
            async with self._lifecycle.metadata_pool.acquire() as conn:
                await lock_active_thread(conn, scope.active_thread)
                async with self._operation(scope):
                    thread = await self._saved_thread(scope, str(thread_id))
                    metadata = dict(thread.metadata or {})
                    if only_if_untitled and metadata.get(_TITLE_KEY):
                        return
                    metadata[_TITLE_KEY] = title
                    await (await self._client(scope)).update_thread_async(str(thread_id), metadata=metadata)
        except Exception as exc:
            self._raise_stable(exc)

    async def load_recent_history(self, scope: MemoryScope) -> tuple[MemoryMessage, ...]:
        """Load the SDK's bounded recent window and preserve its durable order."""
        try:
            async with self._operation(scope):

                async def load_messages():
                    return await (await self._thread(scope)).get_messages_async(limit=MAX_RECENT_MEMORY_MESSAGES)

                messages = await run_memory_operation("history_read", load_messages)
            return tuple(_message_model(message) for message in messages)
        except Exception as exc:
            self._raise_stable(exc)

    async def build_bounded_context(
        self,
        scope: MemoryScope,
        query: str,
        recent_messages: tuple[MemoryMessage, ...] = (),
    ) -> MemoryContext:
        """Retrieve bounded cross-thread memory within the exact user and agent scope."""
        eligible_messages = tuple(
            message for message in recent_messages if message.history_enabled and message.role in ("user", "assistant")
        )
        if len(query) > _CONTEXT_QUERY_MAX_CHARS:
            raise AgentMemoryConfigurationError("The memory search query exceeds the supported size")
        if not query.strip():
            return MemoryContext(content="", recent_messages=eligible_messages)
        try:
            async with self._operation(scope):

                async def search():
                    client = await self._client(scope)
                    return await client.search_async(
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

                results = await run_memory_operation(
                    "search",
                    search,
                )
            started = monotonic()
            try:
                normalized = tuple(_search_result_model(result) for result in results)
                content = OracleContextCard(summary="", relevant_results=results).content
            except BaseException as exc:
                record_memory_failure("context_generation", error=exc, started=started)
                raise
            record_memory_measurement("context_generation", result_count=len(normalized), started=started)
            return MemoryContext(
                content=content,
                recent_messages=eligible_messages,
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
        history_enabled: bool = True,
        assistant_metadata: dict[str, Any] | None = None,
        history: tuple[MemoryMessage, ...] | None = None,
    ) -> tuple[str, str]:
        """Append one successful user/assistant pair with deterministic identifiers."""
        _require_bounded_message(user_content)
        _require_bounded_message(assistant_content)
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

        async def append() -> None:
            async with self._operation(scope):
                thread = await self._thread(scope)
                if await already_written(thread):
                    return
                if history is not None:
                    # The last durable message is the write version. It advances with
                    # the SDK write even if the metadata connection drops afterwards.
                    latest = await thread.get_messages_async(limit=1)
                    if (latest[-1].id if latest else None) != (history[-1].id if history else None):
                        raise ActiveThreadConflictError()
                messages = [
                    Message(
                        role="user",
                        content=user_content,
                        id=user_message_id,
                        metadata={"history_enabled": history_enabled},
                    ),
                    Message(
                        role="assistant",
                        content=assistant_content,
                        id=assistant_message_id,
                        metadata={**(assistant_metadata or {}), "history_enabled": history_enabled},
                    ),
                ]
                try:
                    await thread.add_messages_async(messages)
                except Exception:
                    # The SDK may report a failure after persisting the raw pair.
                    if await already_written(thread):
                        return
                    try:
                        await thread.add_messages_async(messages)
                    except Exception:
                        if not await already_written(thread):
                            raise

        try:
            if history is None:
                await run_memory_operation("turn_write", append)
            else:
                self._require_scope(scope)
                async with self._lifecycle.metadata_pool.acquire() as conn:
                    await lock_active_thread(conn, scope.active_thread)
                    await run_memory_operation("turn_write", append)
            return user_message_id, assistant_message_id
        except Exception as exc:
            self._raise_stable(exc)

    async def queue_pending_turn(
        self,
        scope: MemoryScope,
        *,
        turn_id: UUID,
        user_content: str,
        assistant_content: str,
        history_enabled: bool,
        assistant_metadata: dict[str, Any] | None = None,
    ) -> None:
        """Durably record a completed turn until Agent Memory accepts it."""
        self._require_scope(scope)
        pending = PendingMemoryTurn(
            turn_id=turn_id,
            user_id=scope.user_id,
            memory_store_id=scope.memory_store_id,
            thread_id=scope.active_thread.thread_id,
            user_content=user_content,
            assistant_content=assistant_content,
            history_enabled=history_enabled,
            assistant_metadata=assistant_metadata or {},
        )
        try:
            async with self._lifecycle.metadata_pool.acquire() as conn:
                await save_pending_turn(conn, pending)
        except Exception as exc:
            self._raise_stable(exc)

    async def clear_pending_turn(self, scope: MemoryScope, turn_id: UUID) -> None:
        """Remove a completed retry record after its Agent Memory write succeeds."""
        self._require_scope(scope)
        try:
            async with self._lifecycle.metadata_pool.acquire() as conn:
                await delete_pending_turn(conn, turn_id)
        except Exception as exc:
            self._raise_stable(exc)

    async def retry_pending_turns(self, scope: MemoryScope) -> int:
        """Retry a bounded authenticated batch without invoking a model or tool."""
        self._require_scope(scope)
        try:
            async with self._lifecycle.metadata_pool.acquire() as conn:
                pending = await list_pending_turns(conn, scope.user_id, scope.memory_store_id)
            completed = 0
            for turn in pending:
                replay_scope = MemoryScope.create(
                    user_id=scope.user_id,
                    memory_store_id=scope.memory_store_id,
                    active_thread=ActiveMemoryThread(
                        user_id=scope.user_id,
                        memory_store_id=scope.memory_store_id,
                        thread_id=turn.thread_id,
                        version=1,
                        created_at=datetime.now(timezone.utc),
                        updated_at=datetime.now(timezone.utc),
                    ),
                    seal=self._scope_seal,
                    end_user_security_context=scope.end_user_security_context,
                    memory_user_id=scope.memory_user_id,
                )
                try:
                    await self.append_completed_turn(
                        replay_scope,
                        turn_id=turn.turn_id,
                        user_content=turn.user_content,
                        assistant_content=turn.assistant_content,
                        history_enabled=turn.history_enabled,
                        assistant_metadata=turn.assistant_metadata,
                    )
                except AgentMemoryUnavailableError:
                    async with self._lifecycle.metadata_pool.acquire() as conn:
                        await mark_pending_turn_attempt(conn, turn.turn_id)
                    raise
                async with self._lifecycle.metadata_pool.acquire() as conn:
                    await delete_pending_turn(conn, turn.turn_id)
                completed += 1
            return completed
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
        return await self._select_thread(scope)

    async def resume_thread(self, scope: MemoryScope, thread_id: UUID) -> MemoryScope:
        """Make one of the user's saved threads active in its original store."""
        return await self._select_thread(scope, str(thread_id))

    async def _select_thread(
        self, scope: MemoryScope, resume_thread_id: str | None = None, *, delete_current: bool = False
    ) -> MemoryScope:
        self._require_scope(scope)
        try:
            async with self._lifecycle.metadata_pool.acquire() as conn:
                if resume_thread_id is not None or delete_current:
                    await lock_active_thread(conn, scope.active_thread)
                    async with self._operation(scope):
                        await self._saved_thread(scope, resume_thread_id or scope.active_thread.thread_id)
                        if delete_current:
                            client = await self._client(scope)
                            await run_memory_operation(
                                "extraction_wait",
                                lambda: client.wait_for_memory_extraction_async(EXTRACTION_WAIT_TIMEOUT_SECONDS),
                                timeout=EXTRACTION_WAIT_TIMEOUT_SECONDS + 1,
                            )
                            deleted = await run_memory_operation(
                                "deletion",
                                lambda: client.delete_thread_async(scope.active_thread.thread_id),
                            )
                            if not deleted:
                                raise AgentMemoryDeletionError("The conversation could not be deleted")
                            await delete_pending_turns_for_thread(
                                conn,
                                scope.user_id,
                                scope.memory_store_id,
                                scope.active_thread.thread_id,
                            )
                active = await rotate_active_thread(
                    conn,
                    scope.user_id,
                    scope.memory_store_id,
                    expected_version=scope.active_thread.version,
                    resume_thread_id=resume_thread_id,
                )
            rotated = MemoryScope.create(
                user_id=scope.user_id,
                memory_store_id=scope.memory_store_id,
                active_thread=active,
                seal=self._scope_seal,
                end_user_security_context=scope.end_user_security_context,
                memory_user_id=scope.memory_user_id,
            )
            if resume_thread_id is None and not delete_current:
                async with self._operation(rotated):
                    await self._thread(rotated, ensure_exists=True)
            return rotated
        except Exception as exc:
            self._raise_stable(exc, deletion=delete_current)

    async def delete_thread(self, scope: MemoryScope) -> MemoryScope:
        """Forget the current thread and make a fresh thread active."""
        return await self._select_thread(scope, delete_current=True)

    async def delete_user_data(self, scope: MemoryScope) -> None:
        """Delete the authenticated user's Agent Memory data from every store."""
        self._require_scope(scope)

        async def delete_from_store(store_id: str) -> None:
            async with self._lifecycle.deletion_client(store_id) as client:
                await run_memory_operation(
                    "extraction_wait",
                    lambda: client.wait_for_memory_extraction_async(EXTRACTION_WAIT_TIMEOUT_SECONDS),
                    timeout=EXTRACTION_WAIT_TIMEOUT_SECONDS + 1,
                )
                await run_memory_operation(
                    "deletion",
                    lambda: client.delete_user_async(scope.memory_user_id, cascade=True),
                )

        try:
            store_ids = [state.config.memory_store_id for state in self._lifecycle.stores]
            if self._own_row_policy_enabled:
                for store_id in store_ids:
                    await self._lifecycle.ensure_end_user(scope.user_id, store_id)
            async with self._lifecycle.metadata_pool.acquire() as conn:
                await lock_user_memory_state(conn, scope.user_id, store_ids)
                async with self._operation(scope):
                    for store_id in store_ids:
                        await delete_from_store(store_id)
                await delete_user_memory_state(conn, scope.user_id)
        except Exception as exc:
            LOGGER.warning(
                "Agent Memory user deletion did not complete; category=%s database_code=%s",
                type(exc).__name__,
                _database_error_code(exc) if isinstance(exc, oracledb.DatabaseError) else None,
            )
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
