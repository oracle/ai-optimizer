"""Database capability checks for Oracle AI Agent Memory."""

import re
from dataclasses import dataclass

import oracledb

from server.app.database.sql import execute_sql

_MINIMUM_AGENT_MEMORY_VERSION = (23, 4)
_VERSION_PATTERN = re.compile(r"^\s*(\d+)(?:\.(\d+))?")
_STRICT_ERROR_CODES = frozenset()


class AgentMemoryCapabilityError(RuntimeError):
    """Raised when CORE cannot provide a required Agent Memory capability."""


@dataclass(frozen=True)
class AgentMemoryCapabilities:
    """Capabilities relevant to opening a keyword or vector memory store."""

    database_version: str | None
    compatible: str | None
    keyword_available: bool
    vector_available: bool
    vector_unavailable_reason: str | None = None


def _at_least(value: str | None, minimum: tuple[int, int]) -> bool:
    if value is None or (match := _VERSION_PATTERN.match(value)) is None:
        return False
    actual = (int(match.group(1)), int(match.group(2) or 0))
    return actual >= minimum


async def require_agent_memory_baseline(conn: oracledb.AsyncConnection) -> str:
    """Require the database baseline used by persistence and keyword search."""
    rows = await execute_sql(
        conn,
        "SELECT version_full FROM product_component_version WHERE ROWNUM = 1",
        ignored_error_codes=_STRICT_ERROR_CODES,
    )
    version = str(rows[0][0]) if rows and rows[0][0] is not None else None
    if version is None or not _at_least(version, _MINIMUM_AGENT_MEMORY_VERSION):
        raise AgentMemoryCapabilityError(
            "CORE database does not provide the baseline required for Agent Memory persistence and keyword retrieval"
        )
    return version


async def inspect_vector_capability(conn: oracledb.AsyncConnection) -> AgentMemoryCapabilities:
    """Inspect vector prerequisites when a vector-backed store is requested."""
    try:
        version = await require_agent_memory_baseline(conn)
    except AgentMemoryCapabilityError as exc:
        return AgentMemoryCapabilities(
            database_version=None,
            compatible=None,
            keyword_available=False,
            vector_available=False,
            vector_unavailable_reason=str(exc),
        )

    try:
        rows = await execute_sql(
            conn,
            "SELECT value FROM v$parameter WHERE name = 'compatible'",
            ignored_error_codes=_STRICT_ERROR_CODES,
        )
    except oracledb.DatabaseError:
        rows = None
    compatible = str(rows[0][0]) if rows and rows[0][0] is not None else None
    vector_available = _at_least(compatible, _MINIMUM_AGENT_MEMORY_VERSION)
    reason = None
    if not vector_available:
        reason = "CORE database vector capability is unavailable or cannot be verified"
    return AgentMemoryCapabilities(
        database_version=version,
        compatible=compatible,
        keyword_available=True,
        vector_available=vector_available,
        vector_unavailable_reason=reason,
    )
