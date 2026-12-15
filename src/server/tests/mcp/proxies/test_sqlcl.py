"""
Copyright (c) 2024, 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.

Tests for SQLcl Proxies
"""
# spell-checker: disable

import asyncio
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StdioTransport
from fastmcp.exceptions import ToolError
from fastmcp.server.context import Context
from fastmcp.server.providers.proxy import ProxyProvider, ProxyTool
from mcp.types import TextContent
from pydantic import SecretStr

from server.app.core.mcp import mcp
from server.app.core.settings import settings
from server.app.database.schemas import DatabaseConfig
from server.app.mcp.proxies import sqlcl


@pytest.fixture(autouse=True)
def _isolate_saved_connection_aliases(monkeypatch):
    monkeypatch.setattr(sqlcl, "_saved_connection_aliases", set())
    monkeypatch.setattr(sqlcl, "_stored_connection_aliases", set())
    monkeypatch.setattr(sqlcl, "_sqlcl_call_state", sqlcl._SQLclCallState())


class _DummyClient:
    """Async client stub returning configurable resources."""

    def __init__(self, tools=None, prompts=None, resources=None, raise_on_enter: bool = False):
        self._tools = tools or []
        self._prompts = prompts or []
        self._resources = resources or []
        self._raise_on_enter = raise_on_enter

    async def __aenter__(self):
        """Enter the async context, optionally raising."""
        if self._raise_on_enter:
            raise RuntimeError("boom")
        return self

    async def __aexit__(self, exc_type, exc, tb):
        """Exit without suppressing exceptions."""
        return False

    async def list_tools(self):
        """Return configured tools."""
        return self._tools

    async def list_prompts(self):
        """Return configured prompts."""
        return self._prompts

    async def list_resources(self):
        """Return configured resources."""
        return self._resources


async def test_verify_backend_success(caplog):
    """_verify_backend returns True when backend exposes capabilities."""
    caplog.set_level("INFO")
    client = _DummyClient(
        tools=[SimpleNamespace(name="tool1")],
        prompts=[SimpleNamespace(name="prompt1")],
        resources=[],
    )
    assert await sqlcl._verify_backend(cast(Client[Any], client)) is True
    assert "tool(s)" in caplog.records[-1].msg


async def test_verify_backend_empty():
    """_verify_backend returns False when nothing is listed."""
    client = _DummyClient()
    assert await sqlcl._verify_backend(cast(Client[Any], client)) is False


async def test_verify_backend_exception(caplog):
    """_verify_backend handles client open failures gracefully."""
    caplog.set_level("WARNING")
    client = _DummyClient(raise_on_enter=True)
    assert await sqlcl._verify_backend(cast(Client[Any], client)) is False
    assert "failed to open client" in caplog.text


async def test_verify_backend_resource_failure_does_not_block_tools(caplog):
    """A failure listing resources must not prevent the proxy from mounting when tools exist."""
    caplog.set_level("WARNING")

    class _PartialClient(_DummyClient):
        async def list_resources(self):
            raise RuntimeError("invalid resource URL")

    client = _PartialClient(tools=[SimpleNamespace(name="tool1")])
    assert await sqlcl._verify_backend(cast(Client[Any], client)) is True
    assert "failed to list resources" in caplog.text


async def test_create_connection_store_success(monkeypatch):
    """_create_connection_store issues expected SQLcl commands."""
    recorded: dict[str, Any] = {}

    class DummyProc:
        """Subprocess stand-in capturing stdin and args."""

        def __init__(self):
            self.killed = False
            self.waited = False

        async def communicate(self, data):
            recorded["input"] = data.decode()
            return b"", b""

        def kill(self):
            self.killed = True

        async def wait(self):
            self.waited = True

    dummy_proc = DummyProc()

    async def _fake_exec(*args, **kwargs):
        recorded["exec_args"] = args
        return dummy_proc

    monkeypatch.setattr(sqlcl.asyncio, "create_subprocess_exec", _fake_exec)

    async def _passthrough(coro, timeout):
        return await coro

    monkeypatch.setattr(sqlcl.asyncio, "wait_for", AsyncMock(side_effect=_passthrough))

    created = await sqlcl._create_connection_store(
        sqlcl_binary="/usr/bin/sql",
        alias="TEST",
        username="scott",
        password="tiger",
        dsn="db",
        env={"VAR": "1"},
        dbtools_home=sqlcl._DBTOOLS_HOME,
    )

    # Command uses flagged credentials rather than inline user/pass@dsn
    input_cmd = recorded["input"]
    assert 'conn -save TEST -savepwd -user "scott" -password "tiger" -url "db"' in input_cmd
    # No connmgr delete — the store is cleared up front
    assert "connmgr delete" not in input_cmd
    # -home flag passed to subprocess
    exec_args = recorded["exec_args"]
    assert "-home" in exec_args
    assert str(sqlcl._DBTOOLS_HOME) in exec_args
    assert not dummy_proc.killed
    assert created is True


async def test_create_connection_store_special_chars(monkeypatch):
    """_create_connection_store quotes credentials containing special characters."""
    recorded: dict[str, Any] = {}

    class DummyProc:
        """Minimal process stub recording stdin."""

        async def communicate(self, data):
            recorded["input"] = data.decode()
            return b"", b""

    dummy_proc = DummyProc()

    async def _fake_exec(*args, **_kwargs):
        return dummy_proc

    async def _passthrough(coro, timeout):
        return await coro

    monkeypatch.setattr(sqlcl.asyncio, "create_subprocess_exec", _fake_exec)
    monkeypatch.setattr(sqlcl.asyncio, "wait_for", AsyncMock(side_effect=_passthrough))

    await sqlcl._create_connection_store(
        sqlcl_binary="/usr/bin/sql",
        alias="TEST",
        username='user"name',
        password="pa@ss/word",
        dsn="db/service",
        env={},
        dbtools_home=sqlcl._DBTOOLS_HOME,
    )

    input_cmd = recorded["input"]
    assert '-user "user\\"name"' in input_cmd
    assert '-password "pa@ss/word"' in input_cmd
    assert '-url "db/service"' in input_cmd


async def test_create_connection_store_flattens_newlines_for_sqlcl_stdin(monkeypatch):
    """Multi-line descriptors are flattened to a single line before SQLcl stdin.

    SQLcl's stdin parser treats \\n as a command boundary. Oracle's descriptor
    whitespace is insignificant, so replacing newlines with spaces at the
    sink preserves semantics while keeping SQLcl's stream coherent.

    Crucially, internal spaces inside descriptor values are NOT disturbed —
    only CR/LF are replaced. A DN like "CN=adb, OU=foo" passes through
    unchanged.
    """
    recorded: dict[str, Any] = {}

    class DummyProc:
        async def communicate(self, data):
            recorded["input"] = data.decode()
            return b"", b""

    async def _fake_exec(*args, **_kwargs):
        return DummyProc()

    async def _passthrough(coro, timeout):
        return await coro

    monkeypatch.setattr(sqlcl.asyncio, "create_subprocess_exec", _fake_exec)
    monkeypatch.setattr(sqlcl.asyncio, "wait_for", AsyncMock(side_effect=_passthrough))

    multiline_dsn = (
        "(DESCRIPTION =\n"
        "  (ADDRESS = (PROTOCOL = tcps)(HOST = h)(PORT = 1522))\n"
        "  (CONNECT_DATA = (SERVICE_NAME = svc))\n"
        '  (SECURITY = (SSL_SERVER_CERT_DN = "CN=h, OU=foo"))\n'
        ")"
    )

    await sqlcl._create_connection_store(
        sqlcl_binary="/usr/bin/sql",
        alias="TEST",
        username="scott",
        password="tiger",
        dsn=multiline_dsn,
        env={},
        dbtools_home=sqlcl._DBTOOLS_HOME,
    )

    input_cmd = recorded["input"]
    # The `conn` line sent to SQLcl contains no raw newlines.
    conn_line, _, _ = input_cmd.partition("\nexit")
    assert "\n" not in conn_line and "\r" not in conn_line
    # Meaningful spaces inside the DN value pass through unchanged —
    # _quote_sqlcl_value escapes the surrounding `"` to `\"`, but the
    # DN contents (including the spaces) are preserved byte-for-byte.
    assert r"\"CN=h, OU=foo\"" in conn_line
    # Descriptor structure (with internal spaces) is preserved.
    assert "(CONNECT_DATA = (SERVICE_NAME = svc))" in conn_line


async def test_create_connection_store_timeout(monkeypatch, caplog):
    """_create_connection_store kills process after timeout."""
    caplog.set_level("ERROR")

    class DummyProc:
        """Process stub that tracks kill invocation."""

        def __init__(self):
            self.killed = False

        async def communicate(self, data):
            raise AssertionError("Unexpected communicate call")  # pragma: no cover

        def kill(self):
            self.killed = True

        async def wait(self):
            return None

    dummy_proc = DummyProc()
    monkeypatch.setattr(sqlcl.asyncio, "create_subprocess_exec", AsyncMock(return_value=dummy_proc))

    async def _raise_timeout(coro, timeout):
        coro.close()
        raise asyncio.TimeoutError

    monkeypatch.setattr(sqlcl.asyncio, "wait_for", AsyncMock(side_effect=_raise_timeout))

    created = await sqlcl._create_connection_store(
        sqlcl_binary="/usr/bin/sql",
        alias="TEST",
        username="scott",
        password="tiger",
        dsn="db",
        env={"VAR": "1"},
        dbtools_home=sqlcl._DBTOOLS_HOME,
    )

    assert dummy_proc.killed is True
    assert "Timed out creating connection store" in caplog.text
    assert created is False


@pytest.fixture
async def reset_sqlcl_provider():
    """Clear the delegate while preserving the process-lifetime provider."""
    await sqlcl._close_transport(sqlcl._sqlcl_provider.clear())
    settings.nl2sql_available = False
    provider_count = len(mcp.providers)
    yield provider_count
    await sqlcl._close_transport(sqlcl._sqlcl_provider.clear())
    settings.nl2sql_available = False
    assert len(mcp.providers) == provider_count


async def test_register_sqlcl_proxy_missing_binary(reset_sqlcl_provider, monkeypatch, caplog):
    """register_sqlcl_proxy logs warning when sqlcl is absent."""
    caplog.set_level("WARNING")
    monkeypatch.setattr(sqlcl.shutil, "which", lambda name: None)

    await sqlcl.register_sqlcl_proxy()

    assert "sql not found" in caplog.text


@pytest.mark.parametrize("level", ["-1", "5", "not-an-integer"])
async def test_register_sqlcl_proxy_rejects_invalid_mcp_level(reset_sqlcl_provider, monkeypatch, level):
    """An invalid SQLcl MCP level fails closed before SQLcl discovery."""
    monkeypatch.setenv("AIO_SQLCL_MCP_LEVEL", level)
    clear_mock = MagicMock()
    monkeypatch.setattr(sqlcl, "_clear_connection_store", clear_mock)

    def _unexpected_sqlcl_lookup(name):
        raise AssertionError(f"SQLcl lookup must not occur for invalid level: {name}")

    monkeypatch.setattr(sqlcl.shutil, "which", _unexpected_sqlcl_lookup)

    with pytest.raises(ValueError, match="AIO_SQLCL_MCP_LEVEL"):
        await sqlcl.register_sqlcl_proxy()
    clear_mock.assert_not_called()


async def test_register_sqlcl_proxy_no_capabilities(reset_sqlcl_provider, monkeypatch, caplog):
    """register_sqlcl_proxy aborts proxy mount if backend exposes no capabilities."""
    caplog.set_level("WARNING")
    monkeypatch.setattr(sqlcl.shutil, "which", lambda name: "/usr/bin/sql")
    verify_mock = AsyncMock(return_value=False)
    store_mock = AsyncMock()
    transport_mock = MagicMock()
    transport_mock.return_value.close = AsyncMock()
    client_mock = MagicMock()
    clear_mock = MagicMock()
    monkeypatch.setattr(sqlcl, "_verify_backend", verify_mock)
    monkeypatch.setattr(sqlcl, "_create_connection_store", store_mock)
    monkeypatch.setattr(sqlcl, "_clear_connection_store", clear_mock)
    monkeypatch.setattr(sqlcl, "_preflight_check", AsyncMock(return_value=True))
    monkeypatch.setattr(sqlcl, "StdioTransport", transport_mock)
    monkeypatch.setattr(sqlcl, "Client", client_mock)

    # No databases configured — so no store calls expected
    settings.database_configs = []

    await sqlcl.register_sqlcl_proxy()

    assert "skipping mount — no capabilities discovered" in caplog.text
    clear_mock.assert_called_once()
    store_mock.assert_not_called()


async def test_register_sqlcl_proxy_success(reset_sqlcl_provider, monkeypatch):
    """register_sqlcl_proxy clears store, creates connections, then mounts proxy."""
    monkeypatch.setattr(sqlcl.shutil, "which", lambda name: "/usr/bin/sql")

    transport_mock = MagicMock()
    client_mock = MagicMock()
    verify_mock = AsyncMock(return_value=True)
    clear_mock = MagicMock()

    monkeypatch.setattr(sqlcl, "StdioTransport", transport_mock)
    monkeypatch.setattr(sqlcl, "Client", client_mock)
    monkeypatch.setattr(sqlcl, "_verify_backend", verify_mock)
    monkeypatch.setattr(sqlcl, "_clear_connection_store", clear_mock)
    preflight_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(sqlcl, "_preflight_check", preflight_mock)

    provider_count = reset_sqlcl_provider

    store_calls: list[dict] = []

    async def _fake_store(**kwargs):
        store_calls.append(kwargs)
        return True

    monkeypatch.setattr(sqlcl, "_create_connection_store", _fake_store)

    good = DatabaseConfig(
        alias="APP", username="scott", password=SecretStr("tiger"), dsn="db", config_dir="/tmp/custom"
    )
    core = DatabaseConfig(alias="CORE", username="owner", password=SecretStr("owner-password"), dsn="db")
    managed = DatabaseConfig(
        alias="MANAGED",
        username="member",
        password=SecretStr("member-password"),
        dsn="db",
        managed_by="dds:APP",
    )
    settings.database_configs = [good, core, managed]

    monkeypatch.setenv("TNS_ADMIN", "/env/tns")

    result = await sqlcl.register_sqlcl_proxy()

    # Store cleared before anything else
    clear_mock.assert_called_once()

    # Every complete connection is available; authorization is enforced when connecting.
    assert {call["alias"] for call in store_calls} == {"APP", "CORE", "MANAGED"}
    call = next(call for call in store_calls if call["alias"] == "APP")
    assert call["alias"] == "APP"
    assert call["env"]["TNS_ADMIN"] == "/tmp/custom"

    # The verified and mounted processes must use the same canonical arguments.
    assert transport_mock.call_count == 1
    transport_args = transport_mock.call_args
    args_list = transport_args.kwargs.get("args", transport_args[1].get("args", []))
    transport_env = transport_args.kwargs.get("env", transport_args[1].get("env", {}))
    preflight_call = preflight_mock.await_args
    assert preflight_call is not None
    preflight_args = preflight_call.args[1]
    preflight_env = preflight_call.args[2]
    assert args_list is preflight_args
    assert transport_env is preflight_env
    assert args_list[args_list.index("-R") + 1] == "4"
    assert "-home" in args_list
    assert str(sqlcl._DBTOOLS_HOME) in args_list
    assert preflight_env["AIO_SQLCL_MCP_LEVEL"] == "4"

    client_mock.assert_called_once_with(transport_mock.return_value)
    assert result is transport_mock.return_value
    assert isinstance(sqlcl._sqlcl_provider.delegate, ProxyProvider)
    assert len(mcp.providers) == provider_count


async def test_register_sqlcl_proxy_can_defer_saved_connections(reset_sqlcl_provider, monkeypatch):
    monkeypatch.setattr(sqlcl.shutil, "which", lambda name: "/usr/bin/sql")
    monkeypatch.setattr(sqlcl, "_clear_connection_store", MagicMock())
    create = AsyncMock(return_value=True)
    monkeypatch.setattr(sqlcl, "_create_connection_store", create)
    monkeypatch.setattr(sqlcl, "_preflight_check", AsyncMock(return_value=True))
    monkeypatch.setattr(sqlcl, "_mount_sqlcl_proxy", AsyncMock(return_value=(MagicMock(), MagicMock())))
    settings.database_configs = [
        DatabaseConfig(alias="APP", username="scott", password=SecretStr("tiger"), dsn="db"),
    ]

    result = await sqlcl.register_sqlcl_proxy(prepare_connections=False)

    assert result is not None
    create.assert_not_awaited()
    assert sqlcl._saved_connection_aliases == set()


async def test_register_sqlcl_proxy_store_error(reset_sqlcl_provider, monkeypatch, caplog):
    """register_sqlcl_proxy logs errors from connection store creation."""
    monkeypatch.setattr(sqlcl.shutil, "which", lambda name: "/usr/bin/sql")
    monkeypatch.setattr(sqlcl, "StdioTransport", MagicMock())
    monkeypatch.setattr(sqlcl, "Client", MagicMock())
    monkeypatch.setattr(sqlcl, "_verify_backend", AsyncMock(return_value=True))
    monkeypatch.setattr(sqlcl, "_clear_connection_store", MagicMock())
    monkeypatch.setattr(sqlcl, "_preflight_check", AsyncMock(return_value=True))

    async def _raise_store(**kwargs):
        raise RuntimeError("store failed")

    monkeypatch.setattr(sqlcl, "_create_connection_store", _raise_store)
    settings.database_configs = [
        DatabaseConfig(alias="APP", username="scott", password=SecretStr("tiger"), dsn="db"),
    ]

    caplog.set_level("ERROR")

    await sqlcl.register_sqlcl_proxy()

    assert "store failed" in caplog.text


async def test_ensure_sqlcl_saved_connection_recreates_alias(monkeypatch):
    """ensure_sqlcl_saved_connection recreates one saved alias from live settings."""
    sqlcl_binary = "/usr/bin/sql"
    monkeypatch.setattr(sqlcl.shutil, "which", lambda name: sqlcl_binary)
    create_mock = AsyncMock(return_value=True)
    refresh_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(sqlcl, "_create_connection_store", create_mock)
    monkeypatch.setattr(sqlcl, "_refresh_sqlcl_proxy_unlocked", refresh_mock)

    settings.database_configs = [
        DatabaseConfig(
            alias="APP",
            username="scott",
            password=SecretStr("tiger"),
            dsn="db",
            config_dir="/tmp/custom",
        )
    ]
    monkeypatch.setenv("TNS_ADMIN", "/env/tns")

    ok = await sqlcl.ensure_sqlcl_saved_connection("APP")

    assert ok is True
    create_mock.assert_awaited_once()
    await_args = create_mock.await_args
    assert await_args is not None
    call = await_args.kwargs
    assert call["sqlcl_binary"] == sqlcl_binary
    assert call["alias"] == "APP"
    assert call["username"] == "scott"
    assert call["password"] == "tiger"
    assert call["dsn"] == "db"
    assert call["env"]["TNS_ADMIN"] == "/tmp/custom"
    assert call["dbtools_home"] == sqlcl._DBTOOLS_HOME
    refresh_mock.assert_awaited_once_with(prepare_connections=False, reset_store=False)


async def test_ensure_sqlcl_saved_connection_returns_false_when_alias_unknown(monkeypatch):
    """ensure_sqlcl_saved_connection is a no-op when the alias is not configured."""
    monkeypatch.setattr(sqlcl.shutil, "which", lambda name: "/usr/bin/sql")
    create_mock = AsyncMock()
    monkeypatch.setattr(sqlcl, "_create_connection_store", create_mock)
    settings.database_configs = []

    ok = await sqlcl.ensure_sqlcl_saved_connection("CORE")

    assert ok is False
    create_mock.assert_not_called()


async def test_ensure_sqlcl_saved_connection_restores_core_and_managed_aliases(monkeypatch):
    monkeypatch.setattr(sqlcl.shutil, "which", lambda name: "/usr/bin/sql")
    create_mock = AsyncMock(return_value=True)
    refresh_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(sqlcl, "_create_connection_store", create_mock)
    monkeypatch.setattr(sqlcl, "_refresh_sqlcl_proxy_unlocked", refresh_mock)
    settings.database_configs = [
        DatabaseConfig(alias="CORE", username="owner", password=SecretStr("owner-password"), dsn="db"),
        DatabaseConfig(
            alias="MANAGED",
            username="member",
            password=SecretStr("member-password"),
            dsn="db",
            managed_by="dds:APP",
        ),
    ]

    assert await sqlcl.ensure_sqlcl_saved_connection("CORE") is True
    assert await sqlcl.ensure_sqlcl_saved_connection("MANAGED") is True
    assert {call.kwargs["alias"] for call in create_mock.await_args_list} == {"CORE", "MANAGED"}
    assert refresh_mock.await_count == 2
    assert all(
        call.kwargs == {"prepare_connections": False, "reset_store": False} for call in refresh_mock.await_args_list
    )


async def test_ensure_sqlcl_saved_connection_coalesces_repeated_requests(monkeypatch):
    monkeypatch.setattr(sqlcl.shutil, "which", lambda name: "/usr/bin/sql")
    create_mock = AsyncMock(return_value=True)

    async def _refresh(**_kwargs):
        sqlcl._saved_connection_aliases.update(sqlcl._stored_connection_aliases)
        return True

    refresh_mock = AsyncMock(side_effect=_refresh)
    monkeypatch.setattr(sqlcl, "_create_connection_store", create_mock)
    monkeypatch.setattr(sqlcl, "_refresh_sqlcl_proxy_unlocked", refresh_mock)
    settings.database_configs = [
        DatabaseConfig(alias="APP", username="scott", password=SecretStr("tiger"), dsn="db"),
    ]

    assert await sqlcl.ensure_sqlcl_saved_connection("APP") is True
    assert await sqlcl.ensure_sqlcl_saved_connection("app") is True

    create_mock.assert_awaited_once()
    refresh_mock.assert_awaited_once()


async def test_warm_sqlcl_connections_materializes_complete_aliases(monkeypatch):
    monkeypatch.setattr(sqlcl.shutil, "which", lambda name: "/usr/bin/sql")
    create = AsyncMock(return_value=True)
    refresh = AsyncMock(return_value=True)
    monkeypatch.setattr(sqlcl, "_create_connection_store", create)
    monkeypatch.setattr(sqlcl, "_refresh_sqlcl_proxy_unlocked", refresh)
    settings.database_configs = [
        DatabaseConfig(alias="APP", username="scott", password=SecretStr("tiger"), dsn="db"),
        DatabaseConfig(alias="INCOMPLETE", username="scott", dsn="db"),
        DatabaseConfig(alias="MANAGED", username="member", password=SecretStr("secret"), dsn="db"),
    ]

    await sqlcl.warm_sqlcl_connections()

    assert [call.kwargs["alias"] for call in create.await_args_list] == ["APP", "MANAGED"]
    refresh.assert_awaited_once_with(prepare_connections=False, reset_store=False)


async def test_register_sqlcl_proxy_creation_failure(reset_sqlcl_provider, monkeypatch, caplog):
    """register_sqlcl_proxy logs and exits on proxy creation failure."""
    caplog.set_level("ERROR")
    monkeypatch.setattr(sqlcl.shutil, "which", lambda name: "/usr/bin/sql")
    monkeypatch.setattr(sqlcl, "_clear_connection_store", MagicMock())
    monkeypatch.setattr(sqlcl, "_preflight_check", AsyncMock(return_value=True))
    monkeypatch.setattr(sqlcl, "StdioTransport", MagicMock(side_effect=RuntimeError("transport boom")))
    settings.database_configs = []

    await sqlcl.register_sqlcl_proxy()

    assert "Failed to create SQLcl MCP proxy" in caplog.text


def test_clear_connection_store(monkeypatch, tmp_path, caplog):
    """_clear_connection_store removes stale content and copies the template."""
    caplog.set_level("INFO")
    fake_home = tmp_path / "etc" / "dbtools"
    fake_home.mkdir(parents=True)
    (fake_home / "stale_file.xml").write_text("old data")

    fake_template = tmp_path / "template"
    fake_template.mkdir()
    (fake_template / "connections.xml").write_text("template data")
    monkeypatch.setattr(sqlcl, "_DBTOOLS_TEMPLATE", fake_template)

    sqlcl._clear_connection_store(fake_home)

    # Directory recreated with template contents and without stale files
    assert fake_home.exists()
    assert not (fake_home / "stale_file.xml").exists()
    assert sorted(p.name for p in fake_home.iterdir()) == ["connections.xml"]
    assert "Prepared connection store" in caplog.text


def test_clear_connection_store_nonexistent(monkeypatch, tmp_path, caplog):
    """_clear_connection_store creates directory when template is absent."""
    caplog.set_level("INFO")
    fake_home = tmp_path / "new_etc" / "dbtools"
    monkeypatch.setattr(sqlcl, "_DBTOOLS_TEMPLATE", tmp_path / "missing")

    sqlcl._clear_connection_store(fake_home)

    assert fake_home.exists()
    assert not list(fake_home.iterdir())
    assert "Prepared connection store" in caplog.text


# ---------------------------------------------------------------------------
# _coerce_schema_defaults
# ---------------------------------------------------------------------------


def test_coerce_schema_defaults_boolean():
    schema = {"properties": {"show_details": {"type": "boolean", "default": "false"}}}
    sqlcl._coerce_schema_defaults(schema)
    assert schema["properties"]["show_details"]["default"] is False


def test_coerce_schema_defaults_boolean_true():
    schema = {"properties": {"verbose": {"type": "boolean", "default": "True"}}}
    sqlcl._coerce_schema_defaults(schema)
    assert schema["properties"]["verbose"]["default"] is True


def test_coerce_schema_defaults_integer():
    schema = {"properties": {"limit": {"type": "integer", "default": "42"}}}
    sqlcl._coerce_schema_defaults(schema)
    assert schema["properties"]["limit"]["default"] == 42


def test_coerce_schema_defaults_number():
    schema = {"properties": {"threshold": {"type": "number", "default": "3.14"}}}
    sqlcl._coerce_schema_defaults(schema)
    assert schema["properties"]["threshold"]["default"] == pytest.approx(3.14)


def test_coerce_schema_defaults_string_unchanged():
    schema = {"properties": {"name": {"type": "string", "default": "hello"}}}
    sqlcl._coerce_schema_defaults(schema)
    assert schema["properties"]["name"]["default"] == "hello"


def test_coerce_schema_defaults_no_default():
    schema = {"properties": {"flag": {"type": "boolean"}}}
    sqlcl._coerce_schema_defaults(schema)
    assert "default" not in schema["properties"]["flag"]


def test_coerce_schema_defaults_already_correct_type():
    schema = {"properties": {"flag": {"type": "boolean", "default": True}}}
    sqlcl._coerce_schema_defaults(schema)
    assert schema["properties"]["flag"]["default"] is True


# ---------------------------------------------------------------------------
# _preflight_check
# ---------------------------------------------------------------------------


async def test_preflight_check_healthy(monkeypatch):
    """Preflight returns True when the process stays running (timeout fires)."""

    class _RunningProc:
        """Process stub that never exits — communicate blocks until killed."""

        pid = 9999

        def __init__(self):
            self.killed = False

        async def communicate(self):
            await asyncio.sleep(60)

        def kill(self):
            self.killed = True

        async def wait(self):
            return None

    proc = _RunningProc()
    monkeypatch.setattr(sqlcl.asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))

    # Use a very short timeout so the test runs fast
    monkeypatch.setattr(sqlcl, "_PREFLIGHT_TIMEOUT", 0.1)

    result = await sqlcl._preflight_check("/usr/bin/sql", ["-mcp"], {})

    assert result is True
    assert proc.killed is True


async def test_preflight_check_java_error(monkeypatch, caplog):
    """Preflight returns False when SQLcl reports a Java version error."""
    caplog.set_level("WARNING")

    class _JavaErrorProc:
        """Process stub that exits immediately with Java error."""

        pid = 9999
        returncode = 1

        async def communicate(self):
            return (b"SQLcl -mcp requires Java 17 and above to run\n", b"")

    monkeypatch.setattr(sqlcl.asyncio, "create_subprocess_exec", AsyncMock(return_value=_JavaErrorProc()))

    async def _passthrough(coro, timeout):
        return await coro

    monkeypatch.setattr(sqlcl.asyncio, "wait_for", AsyncMock(side_effect=_passthrough))

    result = await sqlcl._preflight_check("/usr/bin/sql", ["-mcp"], {})

    assert result is False
    assert "preflight failed" in caplog.text
    assert "requires Java" in caplog.text


async def test_preflight_check_nonzero_exit(monkeypatch, caplog):
    """Preflight returns False when process exits with non-zero return code."""
    caplog.set_level("WARNING")

    class _FailProc:
        """Process stub that exits with rc=2."""

        pid = 9999
        returncode = 2

        async def communicate(self):
            return (b"", b"Something went wrong\n")

    monkeypatch.setattr(sqlcl.asyncio, "create_subprocess_exec", AsyncMock(return_value=_FailProc()))

    async def _passthrough(coro, timeout):
        return await coro

    monkeypatch.setattr(sqlcl.asyncio, "wait_for", AsyncMock(side_effect=_passthrough))

    result = await sqlcl._preflight_check("/usr/bin/sql", ["-mcp"], {})

    assert result is False
    assert "preflight failed" in caplog.text


async def test_preflight_check_clean_exit(monkeypatch):
    """Preflight returns True when process exits cleanly with rc=0 and no errors."""

    class _CleanProc:
        """Process stub that exits cleanly."""

        pid = 9999
        returncode = 0

        async def communicate(self):
            return (b"", b"")

    monkeypatch.setattr(sqlcl.asyncio, "create_subprocess_exec", AsyncMock(return_value=_CleanProc()))

    async def _passthrough(coro, timeout):
        return await coro

    monkeypatch.setattr(sqlcl.asyncio, "wait_for", AsyncMock(side_effect=_passthrough))

    result = await sqlcl._preflight_check("/usr/bin/sql", ["-mcp"], {})

    assert result is True


async def test_register_sqlcl_proxy_preflight_fails(reset_sqlcl_provider, monkeypatch, caplog):
    """register_sqlcl_proxy returns None when preflight fails."""
    caplog.set_level("WARNING")
    monkeypatch.setattr(sqlcl.shutil, "which", lambda name: "/usr/bin/sql")
    monkeypatch.setattr(sqlcl, "_clear_connection_store", MagicMock())
    monkeypatch.setattr(sqlcl, "_preflight_check", AsyncMock(return_value=False))

    settings.database_configs = []

    result = await sqlcl.register_sqlcl_proxy()

    assert result is None


async def test_preflight_check_spawn_failure(monkeypatch, caplog):
    """Preflight returns False when the subprocess cannot be spawned."""
    caplog.set_level("WARNING")
    monkeypatch.setattr(
        sqlcl.asyncio,
        "create_subprocess_exec",
        AsyncMock(side_effect=PermissionError("Permission denied")),
    )

    result = await sqlcl._preflight_check("/usr/bin/sql", ["-mcp"], {})

    assert result is False
    assert "preflight failed to spawn process" in caplog.text


def test_coerce_schema_defaults_nested():
    schema = {
        "properties": {
            "opts": {
                "type": "object",
                "properties": {"enabled": {"type": "boolean", "default": "true"}},
            }
        }
    }
    sqlcl._coerce_schema_defaults(schema)
    assert schema["properties"]["opts"]["properties"]["enabled"]["default"] is True


# ---------------------------------------------------------------------------
# refresh_sqlcl_proxy
# ---------------------------------------------------------------------------


async def test_sqlcl_provider_is_empty_without_delegate():
    """The stable provider exposes no capabilities while SQLcl is unavailable."""
    provider = sqlcl._SQLclProvider()

    assert await provider.list_tools() == ()
    assert await provider.get_tool("missing") is None
    assert await provider.list_resources() == ()
    assert await provider.get_resource("resource://missing") is None
    assert await provider.list_resource_templates() == ()
    assert await provider.get_resource_template("resource://{missing}") is None
    assert await provider.list_prompts() == ()
    assert await provider.get_prompt("missing") is None


async def test_sqlcl_provider_sanitizes_delegated_tool_schemas():
    """SQLcl schema defaults are normalized at the stable provider boundary."""
    tool = MagicMock(parameters={"properties": {"limit": {"type": "integer", "default": "10"}}})
    delegate = MagicMock(spec=ProxyProvider)
    delegate.list_tools = AsyncMock(return_value=[tool])
    provider = sqlcl._SQLclProvider()
    provider.replace(MagicMock(), delegate)

    tools = await provider.list_tools()

    assert tools == [tool]
    assert tool.parameters["properties"]["limit"]["default"] == 10


async def test_refresh_sqlcl_proxy_closes_old_and_mounts_new(reset_sqlcl_provider, monkeypatch):
    """Refresh atomically replaces the delegate and closes the old transport."""
    provider_count = reset_sqlcl_provider
    old_transport = MagicMock(close=AsyncMock())
    old_delegate = MagicMock(spec=ProxyProvider)
    new_transport = MagicMock(close=AsyncMock())
    new_delegate = MagicMock(spec=ProxyProvider)
    sqlcl._sqlcl_provider.replace(old_transport, old_delegate)

    async def _fake_unlocked(**kwargs):
        assert kwargs == {"prepare_connections": True, "reset_store": True}
        return (new_transport, new_delegate)

    monkeypatch.setattr(sqlcl, "_register_sqlcl_proxy_unlocked", _fake_unlocked)

    ok = await sqlcl.refresh_sqlcl_proxy()

    assert ok is True
    old_transport.close.assert_awaited_once()
    assert sqlcl._sqlcl_provider.transport is new_transport
    assert sqlcl._sqlcl_provider.delegate is new_delegate
    assert len(mcp.providers) == provider_count
    assert settings.nl2sql_available is True


async def test_proxy_replacement_waits_for_active_sqlcl_calls(reset_sqlcl_provider):
    entered = asyncio.Event()
    release = asyncio.Event()
    old_transport = MagicMock(close=AsyncMock())
    sqlcl._sqlcl_provider.replace(old_transport, MagicMock(spec=ProxyProvider))
    new_transport = MagicMock(close=AsyncMock())
    new_delegate = MagicMock(spec=ProxyProvider)

    async def _active_call():
        async with sqlcl._track_sqlcl_call():
            entered.set()
            await release.wait()

    call_task = asyncio.create_task(_active_call())
    await entered.wait()
    replace_task = asyncio.create_task(sqlcl._replace_active_unlocked((new_transport, new_delegate)))
    await asyncio.sleep(0)

    assert sqlcl._sqlcl_call_state.refresh_pending is True
    assert replace_task.done() is False
    old_transport.close.assert_not_awaited()

    release.set()
    await call_task
    await replace_task

    old_transport.close.assert_awaited_once_with()
    assert sqlcl._sqlcl_provider.transport is new_transport


async def test_cancelled_proxy_replacement_reopens_the_call_gate(reset_sqlcl_provider):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def _active_call():
        async with sqlcl._track_sqlcl_call():
            entered.set()
            await release.wait()

    call_task = asyncio.create_task(_active_call())
    await entered.wait()
    replace_task = asyncio.create_task(sqlcl._replace_active_unlocked((MagicMock(), MagicMock())))
    await asyncio.sleep(0)
    assert sqlcl._sqlcl_call_state.refresh_pending is True

    replace_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await replace_task

    assert sqlcl._sqlcl_call_state.refresh_pending is False
    release.set()
    await call_task


async def test_refresh_sqlcl_proxy_handles_register_failure(reset_sqlcl_provider, monkeypatch, caplog):
    """A failed rebuild leaves state cleared and nl2sql_available False, but never raises."""
    caplog.set_level("ERROR")
    old_transport = MagicMock(close=AsyncMock())
    sqlcl._sqlcl_provider.replace(old_transport, MagicMock(spec=ProxyProvider))

    async def _boom(**_kwargs):
        raise RuntimeError("register boom")

    monkeypatch.setattr(sqlcl, "_register_sqlcl_proxy_unlocked", _boom)

    ok = await sqlcl.refresh_sqlcl_proxy()

    assert ok is False
    old_transport.close.assert_awaited_once()
    assert sqlcl._sqlcl_provider.transport is None
    assert sqlcl._sqlcl_provider.delegate is None
    assert settings.nl2sql_available is False
    assert "SQLcl proxy refresh failed" in caplog.text


async def test_refresh_sqlcl_proxy_unlocked_returns_none(reset_sqlcl_provider, monkeypatch):
    """When the underlying register returns None (e.g. no sqlcl binary), state stays cleared."""
    old_transport = MagicMock(close=AsyncMock())
    sqlcl._sqlcl_provider.replace(old_transport, MagicMock(spec=ProxyProvider))

    async def _none(**_kwargs):
        return None

    monkeypatch.setattr(sqlcl, "_register_sqlcl_proxy_unlocked", _none)

    ok = await sqlcl.refresh_sqlcl_proxy()

    assert ok is False
    old_transport.close.assert_awaited_once()
    assert sqlcl._sqlcl_provider.transport is None
    assert sqlcl._sqlcl_provider.delegate is None
    assert settings.nl2sql_available is False


async def test_refresh_sqlcl_proxy_serializes_concurrent_calls(reset_sqlcl_provider, monkeypatch):
    """Two concurrent refreshes execute sequentially under _refresh_lock."""
    overlap = {"max_inflight": 0, "inflight": 0}
    gate = asyncio.Event()

    async def _slow_register(**kwargs):
        assert kwargs == {"prepare_connections": True, "reset_store": True}
        overlap["inflight"] += 1
        overlap["max_inflight"] = max(overlap["max_inflight"], overlap["inflight"])
        # First call blocks until released; second should not start meanwhile
        if overlap["inflight"] == 1 and not gate.is_set():
            gate.set()
            await asyncio.sleep(0.05)
        overlap["inflight"] -= 1
        return (MagicMock(close=AsyncMock()), MagicMock(spec=ProxyProvider))

    monkeypatch.setattr(sqlcl, "_register_sqlcl_proxy_unlocked", _slow_register)

    await asyncio.gather(sqlcl.refresh_sqlcl_proxy(), sqlcl.refresh_sqlcl_proxy())

    assert overlap["max_inflight"] == 1


async def test_discovered_proxy_tool_routes_through_refreshed_transport():
    """A cached proxy tool resolves the current SQLcl transport when called."""
    old_backend = FastMCP("old-sqlcl")
    new_backend = FastMCP("new-sqlcl")

    @old_backend.tool(name="version", annotations={"read_only_hint": True})
    def old_version() -> str:
        return "old"

    @new_backend.tool(name="version", annotations={"read_only_hint": True})
    def new_version() -> str:
        return "new"

    provider = sqlcl._SQLclProvider()
    provider.replace(cast(StdioTransport, old_backend), provider.create_delegate())
    frontend = FastMCP("frontend")
    frontend.add_provider(provider, namespace="sqlcl")
    discovered = await provider.get_tool("version")
    assert discovered is not None

    provider.replace(cast(StdioTransport, new_backend), provider.create_delegate())
    result = await cast(ProxyTool, discovered).run({}, context=Context(frontend))

    content = result.content[0]
    assert isinstance(content, TextContent)
    assert content.text == "new"


async def test_proxy_tools_limit_member_authorization_to_nl2sql():
    backend = FastMCP("sqlcl")

    @backend.tool(name="connect")
    def connect() -> str:
        return "connected"

    @backend.tool(name="schema_information", annotations={"read_only_hint": True})
    def schema_information() -> str:
        return "schema"

    @backend.tool(name="sql_run")
    def sql_run(sql: str) -> str:
        return sql

    @backend.tool(name="request_status", annotations={"read_only_hint": True})
    def request_status() -> str:
        return "done"

    @backend.tool(name="execute")
    def execute() -> str:
        return "write"

    provider = sqlcl._SQLclProvider()
    for name in ("connect", "schema_information", "sql_run", "request_status"):
        member_tool = provider._sanitize_tool(await backend.get_tool(name))
        assert member_tool is not None and member_tool.auth is None
    admin_tool = provider._sanitize_tool(await backend.get_tool("execute"))

    assert admin_tool is not None and admin_tool.auth is not None


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT * FROM employees",
        'SELECT "Employee Name" FROM "Employees"',
        "SELECT 'update; delete' AS text FROM dual;",
        "WITH current_rows AS (SELECT * FROM employees) SELECT * FROM current_rows",
        "/* report */ SELECT COUNT(*) FROM employees -- current total",
    ],
)
def test_member_sql_accepts_single_read_query(statement):
    assert sqlcl._is_read_only_sql(statement) is True


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE employees SET salary = 0",
        "DELETE FROM employees",
        "SELECT * FROM employees FOR UPDATE",
        "SELECT * FROM employees; DELETE FROM employees",
        "BEGIN NULL; END;",
        "WITH FUNCTION mutate RETURN NUMBER IS BEGIN RETURN 1; END; SELECT mutate() FROM dual",
        "SELECT DBMS_LOCK.SLEEP(1) FROM dual",
        'SELECT "DBMS_LOCK".SLEEP(1) FROM dual',
        "SELECT UTL_HTTP.REQUEST('https://example.test') FROM dual",
        "SELECT employee_sequence.NEXTVAL FROM dual",
        "",
    ],
)
def test_member_sql_rejects_non_read_queries(statement):
    assert sqlcl._is_read_only_sql(statement) is False


async def test_member_sql_tool_forwards_select_and_rejects_update(monkeypatch):
    backend = FastMCP("sqlcl")

    @backend.tool(name="sql_run")
    def sql_run(sql: str) -> str:
        return sql

    provider = sqlcl._SQLclProvider()
    provider.replace(cast(StdioTransport, backend), provider.create_delegate())
    frontend = FastMCP("frontend")
    tool = await provider.get_tool("sql_run")
    monkeypatch.setattr(
        sqlcl,
        "get_access_token",
        lambda: SimpleNamespace(claims={"roles": ["member"], "workspace": "user:member"}),
    )
    monkeypatch.setattr(sqlcl, "resolve_effective_tool_alias", lambda workspace: "APP")

    assert isinstance(tool, sqlcl._ReadOnlySQLTool)
    result = await tool.run({"sql": "SELECT 1 FROM dual"}, context=Context(frontend))
    assert isinstance(result.content[0], TextContent)
    assert result.content[0].text == "SELECT 1 FROM dual"

    with pytest.raises(ToolError, match="read-only SELECT"):
        await tool.run({"sql": "DROP TABLE important_data"}, context=Context(frontend))


async def test_member_connect_is_scoped_to_workspace_and_dds_alias(monkeypatch):
    backend = FastMCP("sqlcl")

    @backend.tool(name="connect")
    def connect(connection_name: str) -> str:
        return connection_name

    provider = sqlcl._SQLclProvider()
    provider.replace(cast(StdioTransport, backend), provider.create_delegate())
    tool = await provider.get_tool("connect")
    assert isinstance(tool, sqlcl._AuthorizedConnectTool)
    monkeypatch.setattr(
        sqlcl,
        "get_access_token",
        lambda: SimpleNamespace(claims={"roles": ["member"], "workspace": "user:member"}),
    )
    selected = {"alias": "CORE::GOVERNED_USER"}
    monkeypatch.setattr(sqlcl, "resolve_effective_tool_alias", lambda workspace: selected["alias"])
    sqlcl._saved_connection_aliases.add("core::governed_user")
    frontend = FastMCP("frontend")

    result = await tool.run({"connection_name": "core::governed_user"}, context=Context(frontend))
    assert isinstance(result.content[0], TextContent)
    assert result.content[0].text == "core::governed_user"

    with pytest.raises(ToolError, match="unavailable"):
        await tool.run({"connection_name": "OTHER"}, context=Context(frontend))

    selected["alias"] = "CORE"
    with pytest.raises(ToolError, match="unavailable"):
        await tool.run({"connection_name": "CORE"}, context=Context(frontend))


async def test_admin_can_connect_directly_to_core(monkeypatch):
    backend = FastMCP("sqlcl")

    @backend.tool(name="connect")
    def connect(connection_name: str) -> str:
        return connection_name

    provider = sqlcl._SQLclProvider()
    provider.replace(cast(StdioTransport, backend), provider.create_delegate())
    tool = await provider.get_tool("connect")
    assert isinstance(tool, sqlcl._AuthorizedConnectTool)
    monkeypatch.setattr(
        sqlcl,
        "get_access_token",
        lambda: SimpleNamespace(claims={"roles": ["admin"], "workspace": "user:admin"}),
    )
    sqlcl._saved_connection_aliases.add("core")

    result = await tool.run({"connection_name": "CORE"}, context=Context(FastMCP("frontend")))
    assert isinstance(result.content[0], TextContent)
    assert result.content[0].text == "CORE"


async def test_connect_materializes_a_cold_alias_before_delegating(monkeypatch):
    backend = FastMCP("sqlcl")

    @backend.tool(name="connect")
    def connect(connection_name: str) -> str:
        return connection_name

    provider = sqlcl._SQLclProvider()
    provider.replace(cast(StdioTransport, backend), provider.create_delegate())
    tool = await provider.get_tool("connect")
    assert isinstance(tool, sqlcl._AuthorizedConnectTool)

    expected = MagicMock()
    current_tool = MagicMock(spec=ProxyTool)
    current_tool.run = AsyncMock(return_value=expected)
    current_delegate = MagicMock()
    current_delegate.get_tool = AsyncMock(return_value=current_tool)
    monkeypatch.setattr(sqlcl, "_sqlcl_provider", SimpleNamespace(delegate=current_delegate))
    ensure = AsyncMock(return_value=True)
    monkeypatch.setattr(sqlcl, "ensure_sqlcl_saved_connection", ensure)
    monkeypatch.setattr(
        sqlcl,
        "get_access_token",
        lambda: SimpleNamespace(claims={"roles": ["admin"], "workspace": "user:admin"}),
    )
    arguments = {"connection_name": "CORE"}
    context = Context(FastMCP("frontend"))

    result = await tool.run(arguments, context=context)

    assert result is expected
    ensure.assert_awaited_once_with("CORE")
    current_delegate.get_tool.assert_awaited_once_with("connect")
    current_tool.run.assert_awaited_once_with(arguments, context)
