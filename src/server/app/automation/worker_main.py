"""Standalone automation worker process lifecycle."""

import asyncio
import signal

import server.app.core.environ  # noqa: F401  # side-effect: loads .env
from server.app.core.etc import apply_overlay
from server.app.core.settings import require_core_database_config, settings
from server.app.database.config import close_pool
from server.app.database.registry import init_core_database
from server.app.database.settings import load_settings, row_exists
from server.app.models.connectivity import check_model_reachability
from server.app.models.ollama import load_ollama_models
from server.app.models.registry import apply_env_overrides, load_default_models
from server.app.oci.registry import load_oci_profiles

from .worker import AutomationWorker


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
    await load_ollama_models()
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
        await worker.run()
    finally:
        for database in settings.database_configs:
            await close_pool(database.pool)


def main() -> None:
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
