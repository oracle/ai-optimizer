"""Standalone automation worker process lifecycle."""

import asyncio
import logging
import signal

import server.app.core.environ  # noqa: F401  # side-effect: loads .env
from server.app.agent_memory.lifecycle import close_agent_memory, initialize_agent_memory
from server.app.core.etc import apply_overlay
from server.app.core.settings import require_core_database_config, settings
from server.app.database.config import close_pool
from server.app.database.registry import init_core_database, test_connection
from server.app.database.settings import load_settings, row_exists
from server.app.mcp.prompts.registry import load_factory_prompts, register_mcp_prompts
from server.app.mcp.proxies.sqlcl import close_sqlcl_proxy, register_sqlcl_proxy
from server.app.mcp.tools.registry import register_mcp_tools
from server.app.models.connectivity import check_model_reachability
from server.app.models.ollama import load_ollama_models
from server.app.models.registry import apply_env_overrides, load_default_models
from server.app.oci.registry import load_oci_profiles
from server.app.otel import init_telemetry

from .worker import AutomationWorker

LOGGER = logging.getLogger(__name__)


async def _load_runtime_configuration() -> None:
    await load_default_models()
    apply_env_overrides()
    if await row_exists("CONFIGURED"):
        configured = await load_settings("CONFIGURED")
        if configured is not None:
            configured = configured.model_copy(deep=True)
            configured.database_configs = [
                database for database in configured.database_configs if database.alias.upper() != "CORE"
            ]
            apply_overlay(configured, set(settings.model_fields_set), exclude_fields={"oci_configs", "prompt_configs"})
    await load_oci_profiles()
    load_factory_prompts()
    register_mcp_prompts()
    register_mcp_tools()
    await register_sqlcl_proxy()
    await load_ollama_models()
    for database in settings.database_configs:
        if database.alias.upper() != "CORE" and not database.managed_by:
            try:
                await test_connection(database)
            except Exception as exc:
                LOGGER.warning("Automation database %s is unavailable: %s", database.alias, type(exc).__name__)
    await check_model_reachability()


async def run_worker() -> None:
    core = require_core_database_config()
    await init_core_database(core)
    worker = AutomationWorker()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, worker.stop)
    try:
        await _load_runtime_configuration()
        await initialize_agent_memory(core, settings.model_configs, settings.oci_configs)
        await worker.run()
    finally:
        await close_agent_memory()
        await close_sqlcl_proxy()
        for database in settings.database_configs:
            await close_pool(database.pool)


def main() -> None:
    init_telemetry("ai-optimizer-automation-worker")
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
