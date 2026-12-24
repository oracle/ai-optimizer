"""
Copyright (c) 2024, 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.

SQLcl MCP proxy — discovers the ``sql`` binary, creates connection stores
for each configured database, then mounts a proxy onto the main MCP server.
"""
# spell-checker: ignore sqlcl fastmcp connmgr noupdates savepwd dbtools

import asyncio
import inspect
import logging
import os
import re
import shutil
import tempfile
from collections.abc import Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from fastmcp.exceptions import ToolError
from fastmcp.prompts import Prompt
from fastmcp.resources import Resource, ResourceTemplate
from fastmcp.server.auth import require_roles
from fastmcp.server.context import Context
from fastmcp.server.providers import Provider
from fastmcp.server.providers.proxy import ProxyClient, ProxyProvider, ProxyTool
from fastmcp.tools import Tool, ToolResult
from fastmcp.utilities.versions import VersionSpec
from mcp.server.auth.middleware.auth_context import get_access_token
from pydantic import PrivateAttr

from server.app.core.mcp import mcp
from server.app.core.paths import PROJECT_ROOT
from server.app.core.secrets import reveal
from server.app.core.settings import settings
from server.app.database.config import DdsConnectionError, resolve_effective_tool_alias
from server.app.database.schemas import DatabaseConfig

LOGGER = logging.getLogger(__name__)

_CORE_TNS_ADMIN = PROJECT_ROOT / "server" / "tns_admin"
_DBTOOLS_TEMPLATE = PROJECT_ROOT / "server" / "etc" / "dbtools"
_CONN_STORE_TIMEOUT = 30  # seconds
_PREFLIGHT_TIMEOUT = 5  # seconds — long enough for SQLcl to start, short enough not to delay startup
_VERIFY_TIMEOUT = 30  # seconds — cap how long we wait for SQLcl to enumerate capabilities
_SQLCL_MCP_LEVEL_ENV = "AIO_SQLCL_MCP_LEVEL"

# Maps JSON Schema type names to (target_python_type, converter) pairs.
_TYPE_COERCIONS: dict[str, tuple[type, type]] = {
    "boolean": (bool, bool),  # bool("false") is True — handled specially below
    "integer": (int, int),
    "number": (float, float),
}

_BOOL_STRINGS = {"true": True, "false": False, "1": True, "0": False}
_EXTERNAL_ADMIN_TOOL_AUTH = require_roles("admin", extract=lambda claims: claims.get("roles", ()))


async def _admin_tool_auth(context) -> bool:
    from server.app.auth.job_principal import job_principal  # noqa: PLC0415

    principal = job_principal.get()
    if principal is not None:
        return principal.role == "admin"
    result = _EXTERNAL_ADMIN_TOOL_AUTH(context)
    return await result if inspect.isawaitable(result) else result


_ADMIN_TOOL_AUTH = _admin_tool_auth
_MEMBER_SQLCL_TOOLS = frozenset({"connect", "schema_information", "sql_run", "request_status"})


def automation_tool_role(name: str) -> str:
    """Return the deployment's role boundary for a published MCP tool name."""
    if name.startswith("sqlcl_") and name.removeprefix("sqlcl_") not in _MEMBER_SQLCL_TOOLS:
        return "admin"
    return "member"


_SQL_IGNORED = re.compile(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|--[^\r\n]*|/\*.*?\*/", re.DOTALL)
_BLOCKED_SQL_WORDS = frozenset(
    {
        "ALTER",
        "BEGIN",
        "CALL",
        "COMMIT",
        "CREATE",
        "DECLARE",
        "DELETE",
        "DROP",
        "EXECUTE",
        "FUNCTION",
        "GRANT",
        "INSERT",
        "LOCK",
        "MERGE",
        "NEXTVAL",
        "PROCEDURE",
        "REVOKE",
        "ROLLBACK",
        "SAVEPOINT",
        "TRUNCATE",
        "UPDATE",
    }
)


def _sql_code(sql: str) -> str | None:
    """Remove quoted values and comments from one SQL statement."""
    statement = sql.strip()
    if not statement:
        return None

    def _replace_ignored(match: re.Match[str]) -> str:
        value = match.group()
        return value[1:-1].replace('""', '"') if value.startswith('"') else " "

    unquoted = _SQL_IGNORED.sub(_replace_ignored, statement).strip()
    if any(marker in unquoted for marker in ("'", '"', "/*", "*/")):
        return None
    if unquoted.endswith(";"):
        unquoted = unquoted[:-1]
    return None if not unquoted or ";" in unquoted else unquoted


def _is_read_only_sql(sql: object) -> bool:
    if not isinstance(sql, str):
        return False
    code = _sql_code(sql)
    if code is None:
        return False
    words = re.findall(r"[A-Za-z][A-Za-z0-9_$#]*", code.upper())
    if not words or words[0] not in {"SELECT", "WITH"}:
        return False
    if any(word in _BLOCKED_SQL_WORDS or word.startswith(("DBMS_", "UTL_")) for word in words):
        return False
    return not any(left == "FOR" and right == "UPDATE" for left, right in zip(words, words[1:], strict=False))


class _ReadOnlySQLTool(Tool):
    _delegate: ProxyTool = PrivateAttr()

    @classmethod
    def from_proxy(cls, tool: ProxyTool) -> "_ReadOnlySQLTool":
        wrapped = cls(**tool.model_dump())
        wrapped._delegate = tool
        return wrapped

    async def run(self, arguments: dict[str, Any], context: Context | None = None) -> ToolResult:
        if not _is_admin_request() and _member_sqlcl_alias() is None:
            raise ToolError("NL2SQL requires a permitted database connection")
        if not _is_read_only_sql(arguments.get("sql")):
            raise ToolError("NL2SQL accepts one read-only SELECT statement")
        async with _track_sqlcl_call():
            return await self._delegate.run(arguments, context)


class _TrackedProxyTool(Tool):
    _delegate: ProxyTool = PrivateAttr()

    @classmethod
    def from_proxy(cls, tool: ProxyTool) -> "_TrackedProxyTool":
        wrapped = cls(**tool.model_dump())
        wrapped._delegate = tool
        return wrapped

    async def run(self, arguments: dict[str, Any], context: Context | None = None) -> ToolResult:
        async with _track_sqlcl_call():
            return await self._delegate.run(arguments, context)


class _AuthorizedConnectTool(Tool):
    _delegate: ProxyTool = PrivateAttr()

    @classmethod
    def from_proxy(cls, tool: ProxyTool) -> "_AuthorizedConnectTool":
        wrapped = cls(**tool.model_dump())
        wrapped._delegate = tool
        return wrapped

    async def run(self, arguments: dict[str, Any], context: Context | None = None) -> ToolResult:
        requested = arguments.get("connection_name")
        if not isinstance(requested, str) or not requested:
            raise ToolError("A database connection is required")
        if not _is_admin_request():
            allowed = _member_sqlcl_alias()
            if allowed is None or requested.casefold() != allowed.casefold():
                raise ToolError("The database connection is unavailable to this user")
        if requested.casefold() not in _saved_connection_aliases:
            if not await ensure_sqlcl_saved_connection(requested):
                raise ToolError("The database connection is unavailable")
            delegate = _sqlcl_provider.delegate
            current = await delegate.get_tool("connect") if delegate is not None else None
            if not isinstance(current, ProxyTool):
                raise ToolError("SQLcl is unavailable")
            async with _track_sqlcl_call():
                return await current.run(arguments, context)
        async with _track_sqlcl_call():
            return await self._delegate.run(arguments, context)


def _mcp_claims() -> dict[str, Any]:
    from server.app.auth.job_principal import job_principal  # noqa: PLC0415

    principal = job_principal.get()
    if principal is not None:
        return {"roles": [principal.role], "workspace": principal.workspace, "username": principal.username}
    token = get_access_token()
    claims = getattr(token, "claims", None)
    return claims if isinstance(claims, dict) else {}


def _is_admin_request() -> bool:
    roles = _mcp_claims().get("roles", ())
    return isinstance(roles, (list, tuple, set, frozenset)) and "admin" in roles


def _member_sqlcl_alias() -> str | None:
    workspace = _mcp_claims().get("workspace")
    if not isinstance(workspace, str) or not workspace.startswith("user:"):
        return None
    try:
        alias = resolve_effective_tool_alias(workspace)
    except DdsConnectionError:
        return None
    return None if alias.upper() == "CORE" else alias


def _coerce_schema_defaults(schema: dict) -> None:
    """Coerce string *default* values to match their declared JSON Schema type.

    Mutates *schema* in place.  Walks ``properties`` recursively so nested
    object schemas are also sanitized.
    """
    properties: dict | None = schema.get("properties")
    if not properties:
        return

    for prop_name, prop_schema in properties.items():
        if not isinstance(prop_schema, dict):
            continue

        # Recurse into nested object properties
        if prop_schema.get("type") == "object":
            _coerce_schema_defaults(prop_schema)
            continue

        default = prop_schema.get("default")
        if not isinstance(default, str):
            continue

        declared_type = prop_schema.get("type")
        if declared_type not in _TYPE_COERCIONS:
            continue

        target_type, converter = _TYPE_COERCIONS[declared_type]

        try:
            if target_type is bool:
                coerced = _BOOL_STRINGS.get(default.lower())
                if coerced is None:
                    continue
            else:
                coerced = converter(default)
        except (ValueError, TypeError):
            continue

        LOGGER.warning(
            "SQLcl MCP proxy: coerced default of '%s' from %r to %r",
            prop_name,
            default,
            coerced,
        )
        prop_schema["default"] = coerced


class _SQLclProvider(Provider):
    """Stable provider whose delegate and transport can be replaced."""

    def __init__(self) -> None:
        super().__init__()
        self._delegate: ProxyProvider | None = None
        self._transport: StdioTransport | None = None

    @property
    def delegate(self) -> ProxyProvider | None:
        return self._delegate

    @property
    def transport(self) -> StdioTransport | None:
        return self._transport

    def create_delegate(self) -> ProxyProvider:
        """Create a proxy delegate that resolves the active transport per call."""
        return ProxyProvider(self._create_client)

    def replace(self, transport: StdioTransport, delegate: ProxyProvider) -> StdioTransport | None:
        """Install a verified delegate and return the superseded transport."""
        previous = self._transport
        self._transport = transport
        self._delegate = delegate
        return previous

    def clear(self) -> StdioTransport | None:
        """Remove SQLcl capabilities and return the superseded transport."""
        previous = self._transport
        self._transport = None
        self._delegate = None
        return previous

    def _create_client(self) -> ProxyClient:
        transport = self._transport
        if transport is None:
            raise RuntimeError("SQLcl MCP proxy is unavailable")
        return ProxyClient(transport, mode="auto")

    @staticmethod
    def _sanitize_tool(tool: Tool | None) -> Tool | None:
        if tool is not None and tool.parameters:
            _coerce_schema_defaults(tool.parameters)
        if tool is not None:
            if isinstance(tool, ProxyTool):
                if tool.name == "connect":
                    tool = _AuthorizedConnectTool.from_proxy(tool)
                elif tool.name == "sql_run":
                    tool = _ReadOnlySQLTool.from_proxy(tool)
                else:
                    tool = _TrackedProxyTool.from_proxy(tool)
            tool.auth = None if tool.name in _MEMBER_SQLCL_TOOLS else _ADMIN_TOOL_AUTH
        return tool

    async def _list_tools(self) -> Sequence[Tool]:
        delegate = self._delegate
        if delegate is None:
            return ()
        tools = await delegate.list_tools()
        return [sanitized for tool in tools if (sanitized := self._sanitize_tool(tool)) is not None]

    async def _get_tool(self, name: str, version: VersionSpec | None = None) -> Tool | None:
        delegate = self._delegate
        if delegate is None:
            return None
        return self._sanitize_tool(await delegate.get_tool(name, version))

    async def _list_resources(self) -> Sequence[Resource]:
        return ()

    async def _get_resource(self, uri: str, version: VersionSpec | None = None) -> Resource | None:
        del uri, version
        return None

    async def _list_resource_templates(self) -> Sequence[ResourceTemplate]:
        return ()

    async def _get_resource_template(
        self,
        uri: str,
        version: VersionSpec | None = None,
    ) -> ResourceTemplate | None:
        del uri, version
        return None

    async def _list_prompts(self) -> Sequence[Prompt]:
        return ()

    async def _get_prompt(self, name: str, version: VersionSpec | None = None) -> Prompt | None:
        del name, version
        return None


def _resolve_dbtools_home() -> Path:
    """Return a writable SQLcl connection-store path."""
    override = os.environ.get("AIO_SQLCL_HOME") or os.environ.get("SQLCL_HOME")
    if override:
        return Path(override).expanduser().resolve()
    return Path(tempfile.gettempdir()) / "ai-optimizer" / "sqlcl"


def _sqlcl_mcp_level() -> str:
    """Return the validated SQLcl MCP access level for the child environment."""
    raw_level = os.environ.get(_SQLCL_MCP_LEVEL_ENV, "4")
    try:
        level = int(raw_level)
    except ValueError as exc:
        raise ValueError(f"{_SQLCL_MCP_LEVEL_ENV} must be an integer from 0 to 4; got {raw_level!r}") from exc

    if not 0 <= level <= 4:
        raise ValueError(f"{_SQLCL_MCP_LEVEL_ENV} must be an integer from 0 to 4; got {raw_level!r}")
    return str(level)


_DBTOOLS_HOME = _resolve_dbtools_home()


_sqlcl_provider = _SQLclProvider()
mcp.add_provider(_sqlcl_provider, namespace="sqlcl")
_refresh_lock = asyncio.Lock()
_saved_connection_aliases: set[str] = set()
_stored_connection_aliases: set[str] = set()


class _SQLclCallState:
    def __init__(self) -> None:
        self.condition = asyncio.Condition()
        self.active_calls = 0
        self.refresh_pending = False


_sqlcl_call_state = _SQLclCallState()


@asynccontextmanager
async def _track_sqlcl_call():
    async with _sqlcl_call_state.condition:
        await _sqlcl_call_state.condition.wait_for(lambda: not _sqlcl_call_state.refresh_pending)
        _sqlcl_call_state.active_calls += 1
    try:
        yield
    finally:
        async with _sqlcl_call_state.condition:
            _sqlcl_call_state.active_calls -= 1
            _sqlcl_call_state.condition.notify_all()


@asynccontextmanager
async def _pause_sqlcl_calls_for_refresh():
    try:
        async with _sqlcl_call_state.condition:
            _sqlcl_call_state.refresh_pending = True
            await _sqlcl_call_state.condition.wait_for(lambda: _sqlcl_call_state.active_calls == 0)
        yield
    finally:
        async with _sqlcl_call_state.condition:
            _sqlcl_call_state.refresh_pending = False
            _sqlcl_call_state.condition.notify_all()


def _clear_connection_store(dbtools_home: Path) -> None:
    """Delete and repopulate the connection store at *dbtools_home*."""
    try:
        if dbtools_home.exists():
            shutil.rmtree(dbtools_home)
    except PermissionError as exc:
        LOGGER.error("SQLcl MCP proxy: connection store not writable: %s", exc)
        raise

    dbtools_home.parent.mkdir(parents=True, exist_ok=True)

    if _DBTOOLS_TEMPLATE.exists():
        shutil.copytree(_DBTOOLS_TEMPLATE, dbtools_home, dirs_exist_ok=True)
    else:
        dbtools_home.mkdir(parents=True, exist_ok=True)

    LOGGER.info("Prepared connection store at %s", dbtools_home)


async def _preflight_check(sqlcl_binary: str, args: list[str], env: dict[str, str]) -> bool:
    """Start SQLcl -mcp briefly to check for startup errors (e.g. wrong Java version)."""
    try:
        LOGGER.debug("Preflight: spawning SQLcl process")
        proc = await asyncio.create_subprocess_exec(
            sqlcl_binary,
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
    except Exception as ex:
        LOGGER.warning("SQLcl MCP proxy: preflight failed to spawn process: %s", ex)
        return False

    LOGGER.debug("Preflight: SQLcl spawned (pid=%s), waiting %ss for exit", proc.pid, _PREFLIGHT_TIMEOUT)
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=_PREFLIGHT_TIMEOUT)
    except asyncio.CancelledError:
        proc.kill()
        await proc.wait()
        raise
    except asyncio.TimeoutError:
        # Still running after timeout — process started successfully
        LOGGER.debug("Preflight: SQLcl still running — killing pid %s", proc.pid)
        proc.kill()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except asyncio.TimeoutError:
            LOGGER.warning("Preflight: pid %s did not exit after SIGKILL", proc.pid)
        LOGGER.debug("Preflight: process terminated")
        return True

    # Process exited within timeout — check for errors
    output = (stdout + stderr).decode(errors="replace")
    if proc.returncode != 0 or "requires Java" in output:
        LOGGER.warning(
            "SQLcl MCP proxy: preflight failed (rc=%s): %s",
            proc.returncode,
            output.strip()[:200],
        )
        return False
    return True


async def _verify_backend(client: Client) -> bool:
    """Verify the client exposes tools, prompts, or resources from the SQLcl backend.

    Each capability is enumerated independently so that a single broken list
    (e.g. SQLcl currently emits non-URL resource names that fail Pydantic
    validation) does not abort the whole verification.
    """

    async def _safe_list(label: str, fn):
        try:
            items = await fn()
            return [getattr(it, "name", str(it)) for it in items]
        except Exception as ex:
            LOGGER.warning("SQLcl MCP proxy: failed to list %s: %s", label, ex)
            return []

    try:
        async with client:
            tool_names = await _safe_list("tools", client.list_tools)
            prompt_names = await _safe_list("prompts", client.list_prompts)
            resource_names = await _safe_list("resources", client.list_resources)
    except Exception as ex:
        LOGGER.warning("SQLcl MCP proxy: failed to open client: %s", ex)
        return False

    LOGGER.info(
        "SQLcl MCP proxy: %d tool(s): %s, %d prompt(s): %s, %d resource(s): %s",
        len(tool_names),
        tool_names,
        len(prompt_names),
        prompt_names,
        len(resource_names),
        resource_names,
    )
    return bool(tool_names or prompt_names or resource_names)


def _quote_sqlcl_value(value: str) -> str:
    """Return *value* quoted for SQLcl CLI consumption."""
    escaped = value.replace('"', '\\"')
    return '"' + escaped + '"'


def _flatten_dsn_for_stdin(dsn: str) -> str:
    """Replace CR/LF in a DSN with spaces for SQLcl stdin.

    The Pydantic schema only permits CR/LF inside a connect descriptor,
    where Oracle treats such whitespace as insignificant — so replacing
    them with a single space is semantics-preserving. SQLcl's stdin
    parser treats newlines as command boundaries, hence this narrow
    reshape at the sink rather than at the schema (where it would
    corrupt meaningful spaces inside descriptor *values* like
    SSL_SERVER_CERT_DN).
    """
    return dsn.replace("\r", " ").replace("\n", " ")


async def _create_connection_store(
    sqlcl_binary: str,
    alias: str,
    username: str,
    password: str,
    dsn: str,
    env: dict[str, str],
    dbtools_home: Path,
) -> bool:
    """Create a SQLcl connection store entry for a single database."""
    conn_parts = [
        "conn",
        "-save",
        alias,
        "-savepwd",
        "-user",
        _quote_sqlcl_value(username),
        "-password",
        _quote_sqlcl_value(password),
        "-url",
        _quote_sqlcl_value(_flatten_dsn_for_stdin(dsn)),
    ]
    conn_command = " ".join(conn_parts)

    commands = (
        "\n".join(
            [
                conn_command,
                "exit",
            ]
        )
        + "\n"
    )

    proc = await asyncio.create_subprocess_exec(
        sqlcl_binary,
        "-home",
        str(dbtools_home),
        "/nolog",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )

    try:
        await asyncio.wait_for(proc.communicate(commands.encode()), timeout=_CONN_STORE_TIMEOUT)
        LOGGER.info("Established Connection Store for: %s", alias)
        return True
    except asyncio.CancelledError:
        proc.kill()
        await proc.wait()
        raise
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        LOGGER.error("Timed out creating connection store for: %s", alias)
        return False


def _resolve_saved_connection(alias: str) -> tuple[DatabaseConfig, str, str, str, str] | None:
    db_config = next((cfg for cfg in settings.database_configs if cfg.alias.casefold() == alias.casefold()), None)
    if db_config is None:
        LOGGER.warning("SQLcl saved connection cannot be recreated: alias %s is not configured", alias)
        return None

    db_username = db_config.username
    db_password = reveal(db_config.password)
    db_dsn = db_config.dsn
    if not db_username or not db_password or not db_dsn:
        LOGGER.warning("SQLcl saved connection cannot be recreated: alias %s is missing credentials", alias)
        return None

    sqlcl_binary = shutil.which("sql")
    if not sqlcl_binary:
        LOGGER.warning("SQLcl saved connection cannot be recreated: sql binary not found")
        return None
    return db_config, db_username, db_password, db_dsn, sqlcl_binary


async def ensure_sqlcl_saved_connection(alias: str) -> bool:
    """Ensure *alias* exists in SQLcl's saved-connection store.

    Returns ``True`` when the alias was recreated, ``False`` when it could not
    be recreated from the live application settings.
    """
    if not alias:
        return False

    async with _refresh_lock:
        alias_key = alias.casefold()
        if alias_key in _saved_connection_aliases:
            return True
        if not await _prepare_saved_connection_unlocked(alias):
            return False
        if not await _refresh_sqlcl_proxy_unlocked(prepare_connections=False, reset_store=False):
            LOGGER.error("SQLcl saved connection was recreated but the proxy could not be refreshed")
            return False
        LOGGER.info("Published SQLcl saved connection for alias %s", alias)
        return True


async def _prepare_saved_connection_unlocked(alias: str) -> bool:
    """Create one store entry while the caller holds ``_refresh_lock``."""
    alias_key = alias.casefold()
    if alias_key in _stored_connection_aliases:
        return True
    resolved = _resolve_saved_connection(alias)
    if resolved is None:
        return False
    db_config, db_username, db_password, db_dsn, sqlcl_binary = resolved

    tns_admin = os.environ.get("TNS_ADMIN") or str(_CORE_TNS_ADMIN)
    env_vars = os.environ.copy()
    env_vars["TNS_ADMIN"] = db_config.config_dir or tns_admin
    created = await _create_connection_store(
        sqlcl_binary=sqlcl_binary,
        alias=db_config.alias,
        username=db_username,
        password=db_password,
        dsn=db_dsn,
        env=env_vars,
        dbtools_home=_DBTOOLS_HOME,
    )
    if created:
        _stored_connection_aliases.add(alias_key)
    return created


async def warm_sqlcl_connections() -> None:
    """Materialize configured SQLcl aliases after readiness, one at a time."""
    aliases = tuple(db.alias for db in settings.database_configs if db.username and reveal(db.password) and db.dsn)
    warmed = 0
    for alias in aliases:
        try:
            async with _refresh_lock:
                if await _prepare_saved_connection_unlocked(alias):
                    warmed += 1
        except asyncio.CancelledError:
            raise
        except Exception as ex:
            LOGGER.warning("SQLcl connection warm-up failed for %s; category=%s", alias, type(ex).__name__)
    async with _refresh_lock:
        if _stored_connection_aliases != _saved_connection_aliases:
            await _refresh_sqlcl_proxy_unlocked(prepare_connections=False, reset_store=False)
    LOGGER.info("SQLcl connection warm-up complete aliases=%d configured=%d", warmed, len(aliases))


async def _mount_sqlcl_proxy(
    sqlcl_binary: str, mcp_args: list[str], env_vars: dict[str, str]
) -> tuple[StdioTransport, ProxyProvider] | None:
    """Create and verify a SQLcl transport and its proxy delegate."""
    transport: StdioTransport | None = None
    try:
        LOGGER.debug("SQLcl proxy: creating StdioTransport")
        transport = StdioTransport(
            command=sqlcl_binary,
            args=mcp_args,
            env=env_vars,
            log_file=Path(os.devnull),
        )
        client = Client(transport)
        LOGGER.debug("SQLcl proxy: verifying backend capabilities")
        if not await asyncio.wait_for(_verify_backend(client), timeout=_VERIFY_TIMEOUT):
            LOGGER.warning("SQLcl MCP proxy: skipping mount — no capabilities discovered")
            await transport.close()
            return None

        delegate = _sqlcl_provider.create_delegate()
        LOGGER.info("Prepared SQLcl MCP proxy")
        return transport, delegate
    except asyncio.CancelledError:
        if transport is not None:
            await transport.close()
        raise
    except Exception as ex:
        LOGGER.error("Failed to create SQLcl MCP proxy: %s", ex)
        if transport is not None:
            await transport.close()
        return None


async def _register_sqlcl_proxy_unlocked(
    *,
    prepare_connections: bool = True,
    reset_store: bool = True,
) -> tuple[StdioTransport, ProxyProvider] | None:
    """Discover SQLcl, set up connection stores, and prepare the MCP proxy.

    Caller must hold ``_refresh_lock``. Returns ``(transport, delegate)``
    on success.
    """
    sqlcl_mcp_level = _sqlcl_mcp_level()

    sqlcl_binary = shutil.which("sql")
    if not sqlcl_binary:
        LOGGER.warning("Not enabling SQLcl MCP server, sql not found in PATH.")
        return None

    # Resolve TNS_ADMIN
    tns_admin = os.environ.get("TNS_ADMIN") or str(_CORE_TNS_ADMIN)

    env_vars = os.environ.copy()
    env_vars["TNS_ADMIN"] = tns_admin
    env_vars[_SQLCL_MCP_LEVEL_ENV] = sqlcl_mcp_level

    dbtools_home = _DBTOOLS_HOME

    # 1. Clear and recreate the connection store in a writable location when requested.
    if reset_store:
        try:
            _clear_connection_store(dbtools_home)
            _saved_connection_aliases.clear()
            _stored_connection_aliases.clear()
        except Exception as ex:
            LOGGER.error("Failed to prepare connection store at %s: %s", dbtools_home, ex)
            return None

    # 2. Explicit refreshes populate all aliases; startup leaves them lazy.
    if prepare_connections:
        for db in settings.database_configs:
            # Reveal the SecretStr password before the guard so the narrowed
            # local can flow into ``_create_connection_store`` without a second
            # None-check at the call site.
            db_password = reveal(db.password)
            if not db.username or not db_password or not db.dsn:
                continue

            config_dir = db.config_dir or tns_admin
            db_env = {**env_vars, "TNS_ADMIN": config_dir}

            try:
                created = await _create_connection_store(
                    sqlcl_binary=sqlcl_binary,
                    alias=db.alias,
                    username=db.username,
                    password=db_password,
                    dsn=db.dsn,
                    env=db_env,
                    dbtools_home=dbtools_home,
                )
                if created:
                    _stored_connection_aliases.add(db.alias.casefold())
            except Exception as ex:
                LOGGER.error("Failed to create connection store for %s: %s", db.alias, ex)

    # 2b. Preflight — verify SQLcl -mcp can actually start
    LOGGER.debug("SQLcl proxy: starting preflight check")
    mcp_args = [
        "-mcp",
        "-R",
        sqlcl_mcp_level,
        "-daemon=start",
        "-thin",
        "-noupdates",
        "-home",
        str(dbtools_home),
    ]
    if not await _preflight_check(sqlcl_binary, mcp_args, env_vars):
        return None
    LOGGER.debug("SQLcl proxy: preflight passed")

    # 3. Prepare the SQLcl MCP proxy (reads the same -home store)
    return await _mount_sqlcl_proxy(sqlcl_binary, mcp_args, env_vars)


async def _replace_active_unlocked(result: tuple[StdioTransport, ProxyProvider] | None) -> None:
    """Drain active calls, swap the delegate, then close the old transport."""
    async with _pause_sqlcl_calls_for_refresh():
        if result is None:
            old_transport = _sqlcl_provider.clear()
            _saved_connection_aliases.clear()
        else:
            transport, delegate = result
            old_transport = _sqlcl_provider.replace(transport, delegate)
            _saved_connection_aliases.clear()
            _saved_connection_aliases.update(_stored_connection_aliases)
        if old_transport is not _sqlcl_provider.transport:
            await _close_transport(old_transport)


async def register_sqlcl_proxy(*, prepare_connections: bool = True) -> StdioTransport | None:
    """Startup entrypoint: register the SQLcl proxy and cache the transport."""
    async with _refresh_lock:
        try:
            result = await _register_sqlcl_proxy_unlocked(prepare_connections=prepare_connections)
        except Exception:
            await _replace_active_unlocked(None)
            raise
        await _replace_active_unlocked(result)
        return _sqlcl_provider.transport


async def refresh_sqlcl_proxy() -> bool:
    """Rebuild and replace the SQLcl MCP proxy.

    Called after ``settings.database_configs`` mutates so the SQLcl daemon sees
    the updated connection store.  Best-effort: failures are logged, and
    ``settings.nl2sql_available`` reflects the outcome so the UI stays honest.
    """
    async with _refresh_lock:
        return await _refresh_sqlcl_proxy_unlocked()


async def _refresh_sqlcl_proxy_unlocked(
    *,
    prepare_connections: bool = True,
    reset_store: bool = True,
) -> bool:
    """Refresh the SQLcl MCP proxy while the caller holds ``_refresh_lock``."""
    try:
        result = await _register_sqlcl_proxy_unlocked(
            prepare_connections=prepare_connections,
            reset_store=reset_store,
        )
    except Exception as ex:
        LOGGER.error("SQLcl proxy refresh failed: %s", ex)
        result = None

    await _replace_active_unlocked(result)
    settings.nl2sql_available = _sqlcl_provider.transport is not None
    return _sqlcl_provider.transport is not None


async def _close_transport(transport: StdioTransport | None) -> None:
    """Close a SQLcl MCP proxy transport, swallowing teardown errors."""
    if transport is None:
        return
    try:
        await transport.close()
    except Exception:
        LOGGER.debug("SQLcl proxy transport close error", exc_info=True)


async def close_sqlcl_proxy() -> None:
    """Close the active SQLcl proxy transport and clear its capabilities."""
    async with _refresh_lock:
        await _replace_active_unlocked(None)
        settings.nl2sql_available = False
