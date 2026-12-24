"""
Copyright (c) 2024, 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.

FastAPI application entrypoint.
"""
# spell-checker:ignore fastmcp sqlcl

import asyncio
import contextlib
from contextlib import asynccontextmanager

import oracledb
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastmcp.utilities.lifespan import combine_lifespans
from starlette.middleware import Middleware

import server.app.core.environ  # noqa: F401, E402  # side-effect: loads .env
from _version import __version__
from server.app.agent_memory.lifecycle import close_agent_memory, initialize_agent_memory
from server.app.api.mcp.router import router as mcp_router
from server.app.api.v1.router import router as v1_router
from server.app.auth.dependencies import set_authority_state
from server.app.auth.local import initialize_database_authenticator
from server.app.auth.oidc import initialize_oidc_authenticator
from server.app.auth.repository import AuthAuthorityNotInitialized, verify_authority
from server.app.auth.service import AuthAuthorityUnavailable, authenticator_ready
from server.app.auth.setup import provision_authentication_authority
from server.app.automation.factory import seed_factory_definitions
from server.app.core.etc import apply_overlay, load_config_file
from server.app.core.mcp import MCPOriginMiddleware, mcp
from server.app.core.settings import _client_store, require_core_database_config, settings, validate_auth_configuration
from server.app.database.config import CoreDatabaseUnavailable, close_pool
from server.app.database.registry import init_core_database
from server.app.database.schemas import DatabaseConfig
from server.app.database.settings import (
    load_client_settings,
    load_settings,
    persist_client_settings,
    persist_settings,
    row_exists,
)
from server.app.embed.jobs import (
    get_embed_job_manager,
    run_heartbeat_loop,
    run_reaper_loop,
)
from server.app.mcp.prompts.registry import load_factory_prompts, reconcile_prompt_customizations, register_mcp_prompts
from server.app.mcp.proxies.sqlcl import close_sqlcl_proxy, register_sqlcl_proxy, warm_sqlcl_connections
from server.app.mcp.tools.registry import register_mcp_tools
from server.app.models.connectivity import check_model_reachability
from server.app.models.ollama import load_ollama_models
from server.app.models.registry import apply_env_overrides, dedupe_model_configs, load_default_models
from server.app.oci.registry import load_oci_profiles
from server.app.otel import init_telemetry, instrument_fastapi

init_telemetry()

_AUTHORITY_RETRY_INTERVAL_SECONDS = 5
_STARTUP_MODE = {"provision_authentication_authority": False}

#############################################################################
# APP FACTORY
#############################################################################


async def _apply_configured_overlay(protected: set[str]) -> None:
    """Load CONFIGURED settings from config file or database and apply."""
    source = load_config_file()
    from_file = source is not None

    if not source and await row_exists("CONFIGURED"):
        source = await load_settings("CONFIGURED")

    if source is not None:
        source = source.model_copy(deep=True)
        source.database_configs = [database for database in source.database_configs if database.alias.upper() != "CORE"]
        apply_overlay(source, protected, exclude_fields={"oci_configs", "prompt_configs"})
        has_models = "model_configs" in source.model_fields_set if from_file else bool(source.model_configs)
        if has_models:
            # Restored settings can carry duplicate (provider, id) entries written
            # by older code; the assignment below would otherwise persist them and
            # surface as duplicate rows in the UI. Dedupe so the invariant holds.
            settings.model_configs = dedupe_model_configs(source.model_configs)
            if not from_file:
                apply_env_overrides()
        if source.prompt_configs:
            reconcile_prompt_customizations(source.prompt_configs)


async def _initialize_auth_authority() -> None:
    validate_auth_configuration()
    await verify_authority()
    if settings.auth_mode == "oidc":
        await initialize_oidc_authenticator()
    else:
        initialize_database_authenticator()
    if not authenticator_ready():
        raise AuthAuthorityUnavailable("Authentication for the configured mode is not initialized")


async def _retry_auth_authority_initialization() -> None:
    while True:
        await asyncio.sleep(_AUTHORITY_RETRY_INTERVAL_SECONDS)
        try:
            await _initialize_auth_authority()
        except AuthAuthorityNotInitialized as exc:
            set_authority_state(False, str(exc))
        except Exception as exc:
            set_authority_state(False, str(exc))
            return
        else:
            set_authority_state(True)
            return


async def _initialize_sqlcl_and_agent_memory(core_db: DatabaseConfig) -> None:
    """Initialize independent required runtimes concurrently."""
    sqlcl_task = asyncio.create_task(
        register_sqlcl_proxy(prepare_connections=False),
        name="sqlcl-proxy-initialization",
    )
    try:
        await initialize_agent_memory(core_db, settings.model_configs, settings.oci_configs)
        settings.nl2sql_available = await sqlcl_task is not None
    except BaseException:
        sqlcl_task.cancel()
        with contextlib.suppress(BaseException):
            await sqlcl_task
        raise


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """FastAPI Lifespan"""
    # --- Phase 1: Bootstrap (.env already loaded at import time) ---
    protected: set[str] = set(settings.model_fields_set)
    # --- Phase 2: Init required CORE database ---
    core_db = require_core_database_config()
    await init_core_database(core_db)
    if _STARTUP_MODE["provision_authentication_authority"]:
        await provision_authentication_authority(core_db)
    background_tasks: list[asyncio.Task] = []
    try:
        await _initialize_auth_authority()
    except AuthAuthorityNotInitialized as exc:
        set_authority_state(False, str(exc))
        background_tasks.append(
            asyncio.create_task(
                _retry_auth_authority_initialization(),
                name="auth-authority-initialization-retry",
            )
        )
    except Exception as exc:
        set_authority_state(False, str(exc))
    else:
        set_authority_state(True)

    try:
        # --- Phase 3: Build FACTORY baseline ---
        await load_default_models()
        apply_env_overrides()
        load_factory_prompts()
        await persist_settings("FACTORY", is_current=False)

        # --- Phase 4: Build/load CONFIGURED ---
        await _apply_configured_overlay(protected)

        # --- Phase 4b: Init server client settings ---
        server_cs = await load_client_settings("server")
        if server_cs is None:
            server_cs = settings.client_settings.model_copy(deep=True)
            await persist_client_settings("server", server_cs)
        server_cs.client = "server"
        _client_store["server"] = server_cs

        # --- Phase 5: Post-config startup ---
        await load_oci_profiles()
        await load_ollama_models()
        register_mcp_prompts()
        register_mcp_tools()
        await seed_factory_definitions()

        # Persist after OCI loading so the saved GenAI overlay is retained.
        await persist_settings("CONFIGURED", is_current=True)

        # --- Phase 6: Model reachability ---
        await check_model_reachability()

        # --- Phase 7: Independent SQLcl and Agent Memory runtimes ---
        await _initialize_sqlcl_and_agent_memory(core_db)

        # --- Phase 8: Embed-job heartbeat + reaper ---
        embed_job_manager = get_embed_job_manager()
        background_tasks.extend(
            [
                asyncio.create_task(
                    run_heartbeat_loop(embed_job_manager),
                    name="embed-jobs-heartbeat",
                ),
                asyncio.create_task(
                    run_reaper_loop(embed_job_manager),
                    name="embed-jobs-reaper",
                ),
            ]
        )
        if settings.nl2sql_available:
            background_tasks.append(
                asyncio.create_task(
                    warm_sqlcl_connections(),
                    name="sqlcl-connection-warmup",
                )
            )
        yield
    finally:
        for task in background_tasks:
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
        await close_agent_memory()
        await close_sqlcl_proxy()
        for db in settings.database_configs:
            await close_pool(db.pool)


URL_PREFIX = settings.server_url_prefix.strip("/")
API_PREFIX = "/v1"
MCP_PREFIX = "/mcp"

mcp_app = mcp.http_app(path="/")

app = FastAPI(
    title="Oracle AI Optimizer and Toolkit",
    version=__version__,
    # Docs routes are served by the authenticated v1 router; disable
    # the built-in unauthenticated ones FastAPI would otherwise register.
    docs_url=None,
    openapi_url=None,
    redoc_url=None,
    swagger_ui_oauth2_redirect_url=None,
    root_path=f"/{URL_PREFIX}" if URL_PREFIX else "",
    middleware=[Middleware(MCPOriginMiddleware, path=MCP_PREFIX)],
    lifespan=combine_lifespans(lifespan, mcp_app.lifespan),
    license_info={
        "name": "Universal Permissive License",
        "url": "http://oss.oracle.com/licenses/upl",
    },
)
instrument_fastapi(app)


def create_managed_app() -> FastAPI:
    """Return the app with all-in-one authentication setup enabled."""
    _STARTUP_MODE["provision_authentication_authority"] = True
    return app


@app.exception_handler(CoreDatabaseUnavailable)
async def core_database_unavailable_handler(_request: Request, _exc: CoreDatabaseUnavailable) -> JSONResponse:
    """Translate required CORE dependency failures into a retryable response."""
    return JSONResponse(status_code=503, content={"detail": "CORE database is unavailable"})


@app.exception_handler(oracledb.OperationalError)
async def database_operational_error_handler(_request: Request, _exc: oracledb.OperationalError) -> JSONResponse:
    """Report a temporary database connection failure without exposing connection details."""
    return JSONResponse(status_code=503, content={"detail": "Database is unavailable"}, headers={"Retry-After": "5"})


app.include_router(v1_router, prefix=API_PREFIX)
app.include_router(mcp_router, prefix=MCP_PREFIX)
app.mount(MCP_PREFIX, mcp_app)
