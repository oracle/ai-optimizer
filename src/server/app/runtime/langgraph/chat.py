"""
Copyright (c) 2024, 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.

LangGraph chat orchestration — routing, session management, memory, and streaming.
"""
# spell-checker: ignore checkpointer vecsearch agentspec astream litellm

import asyncio
import logging
from collections.abc import Sequence
from contextlib import suppress
from typing import Any, AsyncGenerator, Awaitable, Callable, Dict, Optional, Union
from weakref import WeakValueDictionary

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langgraph.checkpoint.memory import MemorySaver

from server.app.agentspec.adapters.mcp import connect_sqlcl_database
from server.app.core.schemas import ClientSettings
from server.app.core.secrets import reveal
from server.app.database.config import resolve_effective_tool_alias
from server.app.mcp.prompts.registry import require_factory_text
from server.app.models.litellm_utils import build_oci_litellm_params, find_model
from server.app.oci.registry import find_oci_profile_by_name
from server.app.runtime.common import (
    CLASSIFIER_PROMPT_NAME,
    ROUTE_PROMPTS,
    SYNTHESIS_PROMPT_NAME,
    LLMConfigurationError,
    Route,
    fetch_prompt_for_route,
    fetch_prompt_with_fallback,
    format_history_text,
    format_memory_context,
    llm_error_detail,
    resolve_route,
    validate_classifier_prompt,
    validate_synthesis_template,
)
from server.app.runtime.langgraph.llm_only import (
    PROMPT_NAME as LLM_ONLY_PROMPT,
)
from server.app.runtime.langgraph.llm_only import (
    build_llm_only_graph,
)
from server.app.runtime.langgraph.multi_tool import (
    PROMPT_NAME as COMBINED_PROMPT,
)
from server.app.runtime.langgraph.multi_tool import CombinedSession
from server.app.runtime.langgraph.nl2sql import (
    PROMPT_NAME as NL2SQL_PROMPT,
)
from server.app.runtime.langgraph.nl2sql import (
    build_nl2sql_graph,
)
from server.app.runtime.langgraph.session import (
    AgentGraphSession,
    GraphFlowSession,
    NL2SQLGraphSession,
)
from server.app.runtime.langgraph.vecsearch import (
    PROMPT_NAME as VECSEARCH_PROMPT,
)
from server.app.runtime.langgraph.vecsearch import build_vecsearch_graph

LOGGER = logging.getLogger(__name__)

SessionType = Union[GraphFlowSession, AgentGraphSession, CombinedSession]
_STREAM_HEARTBEAT_INTERVAL = 15.0

ROUTE_PROMPTS.update(
    {
        Route.LLM_ONLY: LLM_ONLY_PROMPT,
        Route.NL2SQL: NL2SQL_PROMPT,
        Route.VECSEARCH: VECSEARCH_PROMPT,
        Route.COMBINED: COMBINED_PROMPT,
    }
)


class ChatOrchestrator:
    """Stateful chat orchestrator for the LangGraph runtime."""

    def __init__(
        self,
        server_url: str,
        resolve_client: Callable[[str], Any],
        api_key: Union[str, Callable[[], str], None] = None,
    ) -> None:
        self._server_url = server_url
        self._api_key = api_key
        self._resolve_client = resolve_client
        self._session_cache: Dict[tuple, tuple[Any, Dict[str, Any], Dict[str, Any]]] = {}
        self._build_lock = asyncio.Lock()
        self._stream_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    @property
    def api_key(self) -> str:
        """Return the configured credential used by direct runtime callers."""
        value = self._api_key() if callable(self._api_key) else self._api_key
        if value is None:
            raise RuntimeError("A request credential is required")
        return value

    def _request_key(self, bearer: str | None) -> str:
        return bearer if bearer is not None else self.api_key

    @staticmethod
    def _validate_llm(cs: Any) -> None:
        """Raise LLMConfigurationError if provider or model ID is missing."""
        if cs.ll_model.provider is None or cs.ll_model.id is None:
            raise LLMConfigurationError("No language model configured. Set a provider and model ID in client settings.")

    @staticmethod
    def _build_identity(cs_dict: Dict[str, Any]) -> Dict[str, Any]:
        """Build a cache-identity dict from settings, excluding chat_history.

        For OCI providers, the resolved profile is folded in — every field
        ``build_oci_litellm_params`` consumes — so a credential rotation,
        auth-mode switch, or compartment/region change invalidates the
        cached graph instead of leaving stale ``model_kwargs`` baked in.
        The profile is resolved by the cached client's ``oci.auth_profile``,
        not by whatever CONFIGURED currently points at, so per-client OCI
        pinning is honoured.
        """
        out = cs_dict.copy()
        ll = out.get("ll_model")
        if isinstance(ll, dict):
            out["ll_model"] = {k: v for k, v in ll.items() if k != "chat_history"}
            if ll.get("provider") == "oci":
                oci_section = out.get("oci")
                profile_name = oci_section.get("auth_profile") if isinstance(oci_section, dict) else None
                profile = find_oci_profile_by_name(profile_name)
                out["_oci_resolved"] = (
                    {
                        "auth_profile": profile.auth_profile,
                        "authentication": profile.authentication,
                        "tenancy": profile.tenancy,
                        "user": profile.user,
                        "fingerprint": profile.fingerprint,
                        "key_file": profile.key_file,
                        "genai_compartment_id": profile.genai_compartment_id,
                        "genai_region": profile.genai_region,
                    }
                    if profile is not None
                    else {"auth_profile": profile_name, "resolved": False}
                )
        return out

    def _build_nl2sql_database_connector(
        self, connection_name: str, model: str, thread_id: str, api_key: str
    ) -> Optional[Callable[[], Awaitable[None]]]:
        """Create a per-session connector for the configured SQLcl database."""
        if not connection_name:
            return None

        async def _connect() -> None:
            await connect_sqlcl_database(
                self._server_url,
                api_key,
                connection_name,
                model,
                thread_id=thread_id,
            )

        return _connect

    def _keys_for_client(self, client: str) -> list:
        """Return cache keys whose first element is *client*."""
        return [k for k in self._session_cache if k[0] == client]

    def invalidate_session(self, client: str) -> None:
        """Remove all cached sessions for the given client."""
        for k in self._keys_for_client(client):
            del self._session_cache[k]

    async def _fetch_validated_prompt(
        self,
        prompt_name: str,
        validate: Callable[[str], bool],
        api_key: str | None = None,
    ) -> str:
        """Fetch *prompt_name* from MCP; fall back to the factory entry
        (mcp/prompts/defaults.py) if fetch fails or *validate* rejects."""
        text = await fetch_prompt_with_fallback(self._server_url, self._request_key(api_key), prompt_name)
        if not validate(text):
            LOGGER.warning("Prompt %r failed structural validation; using factory default", prompt_name)
            return require_factory_text(prompt_name)
        return text

    # -- session factory ---------------------------------------------------

    async def _build_flow_session(self, cs: ClientSettings, api_key: str | None = None) -> GraphFlowSession:
        """Build a vecsearch flow session from client settings."""
        graph = await build_vecsearch_graph(cs, self._server_url, self._request_key(api_key))
        return GraphFlowSession(graph, cs)

    async def _build_agent_session(self, cs: ClientSettings, api_key: str | None = None) -> AgentGraphSession:
        """Build an LLM-only agent session from client settings."""
        graph = await build_llm_only_graph(cs, self._server_url, self._request_key(api_key), checkpointer=MemorySaver())
        return AgentGraphSession(graph)

    async def _build_nl2sql_agent_session(
        self, cs: ClientSettings, client: str = "", api_key: str | None = None
    ) -> NL2SQLGraphSession:
        """Build an NL2SQL agent session from client settings."""
        # Resolve the effective tool alias with the real client id so a Deep Data Security
        # 'connect as' override routes NL2SQL to the end-user connection (and raises
        # DdsConnectionError, surfaced at the chat boundary, when it is unusable).
        connection_name = resolve_effective_tool_alias(client) if client else cs.database.alias
        ll_model = cs.ll_model
        assert ll_model.provider is not None
        assert ll_model.id is not None
        model = f"{ll_model.provider}/{ll_model.id}"
        request_key = self._request_key(api_key)
        connect_database = self._build_nl2sql_database_connector(connection_name, model, client, request_key)
        graph = await build_nl2sql_graph(cs, self._server_url, request_key, checkpointer=MemorySaver())
        return NL2SQLGraphSession(
            graph,
            cs,
            thread_id=client,
            connection_name=connection_name,
            connect_database=connect_database,
        )

    async def _build_combined_session(
        self, cs: ClientSettings, client: str = "", api_key: str | None = None
    ) -> CombinedSession:
        """Build a combined vecsearch + NL2SQL session from client settings."""
        request_key = self._request_key(api_key)
        graph = await build_vecsearch_graph(cs, self._server_url, request_key)
        vs_session = GraphFlowSession(graph, cs)

        connection_name = resolve_effective_tool_alias(client) if client else cs.database.alias
        ll_model = cs.ll_model
        assert ll_model.provider is not None
        assert ll_model.id is not None
        model = f"{ll_model.provider}/{ll_model.id}"
        connect_database = self._build_nl2sql_database_connector(connection_name, model, client, request_key)
        nl2sql_graph = await build_nl2sql_graph(cs, self._server_url, request_key, checkpointer=MemorySaver())
        nl2sql_session = NL2SQLGraphSession(
            nl2sql_graph,
            cs,
            thread_id=client,
            connection_name=connection_name,
            connect_database=connect_database,
        )

        ll_model = cs.ll_model
        assert ll_model.provider is not None
        assert ll_model.id is not None
        classifier_model = f"{ll_model.provider}/{ll_model.id}"
        model_cfg = find_model(ll_model.provider, ll_model.id, enabled_only=False, case_insensitive=True)

        # OCI auth must reach OracleChatLiteLLM via model_kwargs — LiteLLM's
        # OCI provider validates these at request-build time, not via env vars.
        model_kwargs: Dict[str, Any] = {}
        if ll_model.provider == "oci":
            oci_profile = find_oci_profile_by_name(cs.oci.auth_profile)
            if oci_profile:
                model_kwargs.update(build_oci_litellm_params(oci_profile))

        system_prompt, classifier_prompt, synthesis_template = await asyncio.gather(
            fetch_prompt_for_route(Route.COMBINED, self._server_url, request_key),
            self._fetch_validated_prompt(CLASSIFIER_PROMPT_NAME, validate_classifier_prompt, request_key),
            self._fetch_validated_prompt(SYNTHESIS_PROMPT_NAME, validate_synthesis_template, request_key),
        )

        return CombinedSession(
            vs_session,
            nl2sql_session,
            classifier_model,
            system_prompt,
            api_key=reveal(model_cfg.api_key) if model_cfg else None,
            api_base=model_cfg.api_base if model_cfg else None,
            model_kwargs=model_kwargs,
            classifier_prompt=classifier_prompt,
            synthesis_template=synthesis_template,
        )

    async def _build_session(
        self,
        cs: ClientSettings,
        route: Route,
        client: str = "",
        api_key: str | None = None,
    ) -> SessionType:
        """Dispatch to the appropriate session builder for the given route."""
        if route == Route.LLM_ONLY:
            return await self._build_agent_session(cs, api_key)
        if route == Route.NL2SQL:
            return await self._build_nl2sql_agent_session(cs, client=client, api_key=api_key)
        if route == Route.COMBINED:
            return await self._build_combined_session(cs, client=client, api_key=api_key)
        return await self._build_flow_session(cs, api_key)

    # -- session cache -----------------------------------------------------

    async def _get_or_create_session(self, client: str, bearer: str | None = None) -> tuple[SessionType, Route]:
        """Return a session for the current route and request credential."""
        cs = self._resolve_client(client)
        self._validate_llm(cs)
        route = resolve_route(cs.tools_enabled)
        key = (client, route)
        cs_dict = cs.model_dump()
        identity = self._build_identity(cs_dict)

        if bearer is not None:
            return await self._build_session(cs, route, client=client, api_key=bearer), route

        cached = self._session_cache.get(key)
        if cached is not None and cached[2] == identity:
            return cached[0], route

        async with self._build_lock:
            cached = self._session_cache.get(key)
            if cached is not None and cached[2] == identity:
                return cached[0], route
            session = await self._build_session(cs, route, client=client)
            self._session_cache[key] = (session, cs_dict, identity)
        return session, route

    async def refresh_prompts(self) -> None:
        """Re-fetch prompts and rebuild cached sessions."""
        for key, (session, cs_dict, _old_identity) in list(self._session_cache.items()):
            _client, _ = key
            cs = ClientSettings.model_validate(cs_dict)
            # Rebuilds read live OCI state; the old identity would file the
            # new graph under stale metadata and let a rollback re-match it.
            new_identity = self._build_identity(cs_dict)
            new_session: Optional[SessionType] = None
            if isinstance(session, CombinedSession):
                new_session = await self._build_combined_session(cs, client=_client)
            elif isinstance(session, NL2SQLGraphSession):
                new_session = await self._build_nl2sql_agent_session(cs, client=_client)
            elif isinstance(session, AgentGraphSession):
                new_session = await self._build_agent_session(cs)
            elif isinstance(session, GraphFlowSession):
                new_session = await self._build_flow_session(cs)
            if new_session is not None and key in self._session_cache:
                self._session_cache[key] = (new_session, cs_dict, new_identity)

    @staticmethod
    def _history_messages(
        history: Sequence[dict[str, Any]], memory_context: str = ""
    ) -> list[SystemMessage | HumanMessage | AIMessage]:
        messages: list[SystemMessage | HumanMessage | AIMessage] = [
            HumanMessage(content=entry["content"]) if entry["role"] == "user" else AIMessage(content=entry["content"])
            for entry in history
        ]
        if memory_context:
            messages.insert(0, SystemMessage(content=memory_context))
        return messages

    def _memory_context(self, client: str, content: str) -> str:
        """Format memory against the active language model's fixed budget."""
        ll_model = self._resolve_client(client).ll_model
        model = f"{ll_model.provider}/{ll_model.id}" if ll_model.provider and ll_model.id else None
        return format_memory_context(content, model=model)

    # -- execute_chat (non-streaming) -------------------------------------

    async def execute_chat(
        self,
        question: str,
        client: str,
        bearer: str | None = None,
        *,
        history: Sequence[dict[str, Any]] = (),
        memory_context: str = "",
    ) -> Dict[str, Any]:
        """Execute a non-streaming chat and return result with metadata."""
        session, route = await self._get_or_create_session(client, bearer)
        memory_context = self._memory_context(client, memory_context)

        if isinstance(session, CombinedSession):
            answer = await session.execute(
                question,
                thread_id=client,
                history_text=format_history_text(history),
                history_messages=self._history_messages(history, memory_context),
                memory_context=memory_context,
            )
        elif isinstance(session, AgentGraphSession):
            answer = await session.chat(question, history_messages=self._history_messages(history, memory_context))
        else:
            answer = await session.execute(
                question,
                thread_id=client,
                history_text=format_history_text(history),
                memory_context=memory_context,
            )

        metadata = session.last_metadata
        return {
            "result": answer,
            "route": route,
            "vs_metadata": metadata.vs_metadata,
            "sql_metadata": metadata.sql_metadata,
            "token_usage": metadata.token_usage,
            "persistable": metadata.persistable,
        }

    # -- execute_chat_stream (streaming) ----------------------------------

    async def _run_flow_streaming(
        self,
        session: GraphFlowSession,
        route: Route,
        question: str,
        client: str,
        queue: asyncio.Queue,
        history_text: str = "",
        memory_context: str = "",
    ) -> str:
        """Run a flow session with token-by-token streaming via ``astream_events``."""
        LOGGER.debug("Token streaming against route: %s", route)
        answer = await session.execute(
            question,
            thread_id=client,
            history_text=history_text,
            memory_context=memory_context,
            queue=queue,
        )
        token_usage = session.last_metadata.token_usage
        if token_usage:
            await queue.put({"type": "_token_usage", **token_usage.model_dump()})
        return answer

    async def _run_agent_streaming(
        self,
        session: AgentGraphSession,
        history_messages: list,
        question: str,
        queue: asyncio.Queue,
    ) -> str:
        """Run an agent session with token-by-token streaming via ``astream_events``."""
        answer = await session.chat(question, history_messages=history_messages, queue=queue)
        token_usage = session.last_metadata.token_usage
        if token_usage:
            await queue.put({"type": "_token_usage", **token_usage.model_dump()})
        return answer

    # -- shared streaming pipeline -----------------------------------------

    async def _run_combined_streaming(
        self,
        session: CombinedSession,
        history_text: str,
        history_messages: list,
        question: str,
        client: str,
        queue: asyncio.Queue,
    ) -> str:
        """Run a combined session with streaming, delegating to sub-sessions."""
        memory_context = (
            str(history_messages[0].content)
            if history_messages and isinstance(history_messages[0], SystemMessage)
            else ""
        )
        return await session.execute_streaming(
            query=question,
            thread_id=client,
            history_text=history_text,
            history_messages=history_messages,
            queue=queue,
            memory_context=memory_context,
            stream_flow=self._run_flow_streaming,
            stream_agent=self._run_agent_streaming,
        )

    def _create_streaming_task(
        self,
        session: Any,
        route: Route,
        history: Sequence[dict[str, Any]],
        question: str,
        client: str,
        queue: asyncio.Queue,
        memory_context: str,
    ) -> asyncio.Task:
        """Create an asyncio task for the appropriate streaming handler.

        Each route reads only the history representation it consumes, so a
        long conversation doesn't pay to build both forms every turn.
        """
        if isinstance(session, CombinedSession):
            return asyncio.create_task(
                self._run_combined_streaming(
                    session,
                    format_history_text(history),
                    self._history_messages(history, memory_context),
                    question,
                    client,
                    queue,
                )
            )
        if isinstance(session, AgentGraphSession):
            return asyncio.create_task(
                self._run_agent_streaming(session, self._history_messages(history, memory_context), question, queue)
            )
        return asyncio.create_task(
            self._run_flow_streaming(
                session,
                route,
                question,
                client,
                queue,
                history_text=format_history_text(history),
                memory_context=memory_context,
            )
        )

    async def execute_chat_stream(
        self,
        question: str,
        client: str,
        bearer: str | None = None,
        *,
        history: Sequence[dict[str, Any]] = (),
        memory_context: str = "",
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Execute a streaming chat, yielding event dicts as they arrive."""
        session, route = await self._get_or_create_session(client, bearer)
        memory_context = self._memory_context(client, memory_context)
        queue: asyncio.Queue = asyncio.Queue()
        lock = self._stream_locks.setdefault(client, asyncio.Lock())
        async with lock:
            task = self._create_streaming_task(session, route, history, question, client, queue, memory_context)
            loop = asyncio.get_running_loop()
            next_heartbeat = loop.time() + _STREAM_HEARTBEAT_INTERVAL

            try:
                while not task.done() or not queue.empty():
                    try:
                        event = await asyncio.wait_for(
                            queue.get(),
                            timeout=min(0.1, max(0.0, next_heartbeat - loop.time())),
                        )
                    except TimeoutError:
                        if loop.time() >= next_heartbeat:
                            yield {"type": "heartbeat"}
                            next_heartbeat = loop.time() + _STREAM_HEARTBEAT_INTERVAL
                        continue
                    next_heartbeat = loop.time() + _STREAM_HEARTBEAT_INTERVAL
                    yield event
                    if event.get("type") == "error":
                        return

                answer = await task
                metadata = session.last_metadata.model_dump(
                    include={"vs_metadata", "sql_metadata", "persistable"}, exclude_none=True
                )
                yield {
                    **metadata,
                    "type": "_meta",
                    "route": route,
                    "result": answer,
                }
            except Exception as exc:
                LOGGER.error("Streaming execution failed: %s", exc)
                yield {"type": "error", "content": llm_error_detail(exc)}
            finally:
                if not task.done():
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
                elif not task.cancelled():
                    task.exception()
