"""
Copyright (c) 2024, 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.

MCP tool: Document Grading for vector search results.
"""
# spell-checker:ignore acompletion litellm fastmcp ainvoke

import json
import logging
import re
from typing import Literal, Union

from server.app.auth.workspace import mcp_workspace_key
from server.app.core.mcp import mcp
from server.app.core.settings import resolve_client
from server.app.mcp.prompts.registry import find_prompt
from server.app.models.grading import GradeErrorCode, VectorGradeResponse, grade_error
from server.app.models.litellm_utils import LiteLlmModelSpec
from server.app.runtime.langgraph.adapters.litellm import ainvoke_text_from_spec

from .schemas import get_oci_profile

LOGGER = logging.getLogger(__name__)

# Match the whole reply and allow at most one punctuation character, inside or outside quotes.
_GRADE_DECISION = re.compile(
    r"""(?:
        (?P<bare>yes|no)[.!?]?
        | (?P<quote>["'])(?P<quoted>yes|no)
          (?:[.!?](?P=quote)|(?P=quote)[.!?]?)
    )""",
    re.VERBOSE,
)


class GradingFailure(Exception):
    """A bounded grading failure category; never holds model or service text."""

    def __init__(self, code: GradeErrorCode, num_documents: int = 0):
        self.code: GradeErrorCode = code
        self.num_documents = num_documents
        super().__init__(code)


def _format_documents(documents: list[dict]) -> str:
    """Validate all records before extracting passage text."""
    if not isinstance(documents, list) or any(
        not isinstance(doc, dict) or not isinstance(doc.get("page_content"), str) for doc in documents
    ):
        raise GradingFailure("invalid_documents")
    return "\n\n".join(doc["page_content"] for doc in documents)


async def _grade_documents_with_llm(question: str, documents_str: str, spec: LiteLlmModelSpec) -> Literal["yes", "no"]:
    """Accept a complete binary reply with bounded quote and punctuation decoration."""
    prompt_cfg = find_prompt("optimizer_vs-grade")
    if not prompt_cfg:
        raise GradingFailure("missing_prompt")
    try:
        formatted_prompt = prompt_cfg.text.format(question=question, documents=documents_str)
    except (KeyError, IndexError, ValueError):
        raise GradingFailure("invalid_prompt") from None
    try:
        reply = await ainvoke_text_from_spec(spec, formatted_prompt, disable_reasoning=True)
    except Exception:
        raise GradingFailure("service_error") from None
    match = _GRADE_DECISION.fullmatch(reply.strip().lower()) if isinstance(reply, str) else None
    if match is None:
        raise GradingFailure("invalid_response")
    decision = match.group("bare") or match.group("quoted")
    return "yes" if decision == "yes" else "no"


async def _vs_grade_impl(
    question: str,
    documents: list[dict],
    client: str = "CONFIGURED",
) -> VectorGradeResponse:
    """Return a genuine decision, an explicit skipped outcome, or an error."""
    count = len(documents) if isinstance(documents, list) else 0
    try:
        documents_str = _format_documents(documents)
        if not documents_str.strip():
            return VectorGradeResponse(
                status="skipped", skip_reason="empty_documents", formatted_documents="", num_documents=count
            )
        try:
            cs = resolve_client(client)
            enabled = cs.vector_search.grade
        except Exception:
            raise GradingFailure("configuration_error") from None
        if not enabled:
            return VectorGradeResponse(
                status="skipped",
                skip_reason="grading_disabled",
                formatted_documents=documents_str,
                num_documents=count,
            )
        try:
            spec = LiteLlmModelSpec.from_ll_model_settings(cs.ll_model, get_oci_profile(client))
        except Exception:
            raise GradingFailure("configuration_error") from None
        relevant = await _grade_documents_with_llm(question, documents_str, spec)
        return VectorGradeResponse(
            status="success",
            relevant=relevant,
            grading_performed=True,
            num_documents=count,
            formatted_documents=documents_str if relevant == "yes" else "",
        )
    except GradingFailure as exc:
        LOGGER.warning("Relevance grading failed (%s)", exc.code)
        return grade_error(exc.code, count)
    except Exception:
        LOGGER.error("Relevance grading failed (internal_error)")
        return grade_error("internal_error", count)


def _parse_documents(documents: Union[list[dict], str]) -> list[dict]:
    try:
        parsed = json.loads(documents) if isinstance(documents, str) else documents
    except (ValueError, TypeError):
        raise GradingFailure("invalid_documents") from None
    if isinstance(parsed, dict) and parsed.get("status", "success") == "success":
        parsed = parsed.get("documents")
    if not isinstance(parsed, list):
        raise GradingFailure("invalid_documents")
    try:
        _format_documents(parsed)
    except GradingFailure as exc:
        raise GradingFailure(exc.code, len(parsed)) from None
    return parsed


def register_grade_tool():
    """Register the VS grade tool with FastMCP."""

    @mcp.tool(
        name="optimizer_vs_grade",
        title="Document Grading",
        tags={"vector-search", "optimizer"},
        annotations={"read_only_hint": True, "open_world_hint": True},
        timeout=30.0,
    )
    async def grading(
        thread_id: str,
        question: str,
        documents: Union[list[dict], str],
    ) -> VectorGradeResponse:
        """Grade passages; errors have no relevance decision and forward no documents."""
        try:
            parsed = _parse_documents(documents)
        except GradingFailure as exc:
            return grade_error(exc.code, exc.num_documents)
        try:
            client = await mcp_workspace_key(thread_id)
        except Exception:
            return grade_error("configuration_error", len(parsed))
        LOGGER.info("VS Grade (Thread ID: %s, Docs: %d)", thread_id, len(parsed))
        return await _vs_grade_impl(question, parsed, client=client)
