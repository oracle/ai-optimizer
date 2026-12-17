"""
Copyright (c) 2024, 2026, Oracle and/or its affiliates.
Licensed under the Universal Permissive License v1.0 as shown at http://oss.oracle.com/licenses/upl.

Application settings loaded from environment variables and .env file.
"""
# spell-checker: ignore genai

import asyncio
import os
import threading
import warnings
from collections import OrderedDict
from typing import Literal, Optional

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from server.app.core.paths import PROJECT_ROOT
from server.app.core.schemas import ClientSettings
from server.app.database.schemas import DatabaseConfig
from server.app.mcp.prompts.schemas import PromptConfig
from server.app.models.schemas import ModelConfig
from server.app.oci.schemas import OciProfileConfig


class CoreDatabaseConfigurationError(ValueError):
    """Raised when required CORE bootstrap settings are incomplete."""


class SettingsBase(BaseModel):
    """Fields shared between Settings and SettingsResponse."""

    env: str = "dev"
    server_url_prefix: str = ""

    @field_validator("server_url_prefix")
    @classmethod
    def _normalize_url_prefix(cls, v: str) -> str:
        v = v.strip().rstrip("/")
        if v and not v.startswith("/"):
            v = f"/{v}"
        return v

    server_address: str = "0.0.0.0"
    server_port: int = 8000
    server_ssl_cert_file: str = ""
    server_ssl_key_file: str = ""
    log_level: str = "INFO"
    database_configs: list[DatabaseConfig] = []
    oci_configs: list[OciProfileConfig] = []
    model_configs: list[ModelConfig] = []
    prompt_configs: list[PromptConfig] = []
    client_settings: ClientSettings = ClientSettings()
    nl2sql_available: bool = False


class Settings(SettingsBase, BaseSettings):
    """Application settings populated from environment variables / .env file."""

    model_config = SettingsConfigDict(  # should be identical to client.app.core.settings
        env_prefix="AIO_",
        env_file=PROJECT_ROOT / f".env.{os.getenv('AIO_ENV', 'dev')}",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Database — flat fields loaded from AIO_DB_* env vars (excluded from serialization)
    db_username: Optional[str] = Field(default=None, exclude=True)
    db_password: Optional[SecretStr] = Field(default=None, exclude=True)
    db_dsn: Optional[str] = Field(default=None, exclude=True)
    db_wallet_password: Optional[SecretStr] = Field(default=None, exclude=True)
    db_wallet_location: Optional[str] = Field(default=None, exclude=True)
    db_pool_size: int = Field(default=6, ge=1, exclude=True)

    automation_worker_concurrency: int = Field(default=2, ge=1, le=64, exclude=True)
    automation_job_concurrency: int = Field(default=2, ge=1, le=64, exclude=True)
    automation_dequeue_wait_seconds: int = Field(default=5, ge=1, le=60, exclude=True)
    automation_worker_heartbeat_seconds: int = Field(default=10, ge=1, le=300, exclude=True)
    automation_agent_timeout_seconds: int = Field(default=900, ge=1, le=86_400, exclude=True)
    automation_event_retention_days: int = Field(default=30, ge=0, le=36_500, exclude=True)
    automation_artifact_retention_days: int = Field(default=30, ge=0, le=36_500, exclude=True)
    automation_job_retention_days: int = Field(default=0, ge=0, le=36_500, exclude=True)
    automation_local_runner_enabled: bool = Field(default=False, exclude=True)
    automation_kubernetes_runner_enabled: bool = Field(default=False, exclude=True)
    automation_kubernetes_isolated_namespace: str = Field(default="", exclude=True)
    automation_kubernetes_restricted_namespace: str = Field(default="", exclude=True)
    automation_kubernetes_node_label: str = Field(default="", exclude=True)
    automation_kubernetes_pod_pids_limit: int = Field(default=0, ge=0, exclude=True)
    automation_kubernetes_network_enforced: bool = Field(default=False, exclude=True)
    automation_sandbox_max_cpu: float = Field(default=1, gt=0, le=64, exclude=True)
    automation_sandbox_max_memory_mb: int = Field(default=1024, ge=64, le=262_144, exclude=True)
    automation_sandbox_max_processes: int = Field(default=64, ge=1, le=4096, exclude=True)
    automation_sandbox_max_workspace_mb: int = Field(default=1024, ge=1, le=1_048_576, exclude=True)
    automation_sandbox_max_timeout_seconds: int = Field(default=900, ge=1, le=86_400, exclude=True)
    automation_sandbox_max_output_mb: int = Field(default=64, ge=1, le=4096, exclude=True)

    auth_session_absolute_seconds: int = Field(default=28_800, ge=300, exclude=True)
    auth_session_idle_seconds: int = Field(default=1_800, ge=60, exclude=True)
    auth_session_max_per_user: int = Field(default=10, ge=1, le=100, exclude=True)
    auth_account_status_cache_seconds: int = Field(default=30, ge=0, le=300, exclude=True)
    oidc_issuer: Optional[str] = Field(default=None, exclude=True)
    oidc_discovery_url: Optional[str] = Field(default=None, exclude=True)
    oidc_audience: Optional[str] = Field(default=None, exclude=True)
    oidc_required_scopes: list[str] = Field(default_factory=list, exclude=True)
    oidc_admin_subject: Optional[str] = Field(default=None, exclude=True)
    oidc_public_server_url: Optional[str] = Field(default=None, exclude=True)
    oidc_group_diagnostic: Optional[str] = Field(default=None, exclude=True)
    memory_oci_client_id: Optional[str] = Field(default=None, exclude=True)
    memory_oci_client_secret: Optional[SecretStr] = Field(default=None, exclude=True)
    memory_oci_database_scope: Optional[str] = Field(default=None, exclude=True)
    memory_runtime_username: Optional[str] = Field(default=None, exclude=True)
    memory_runtime_password: Optional[SecretStr] = Field(default=None, exclude=True)

    api_key: Optional[SecretStr] = Field(default=None, exclude=True)
    admin_password: Optional[SecretStr] = Field(default=None, exclude=True)

    max_clients: int = Field(default=64, ge=1, exclude=True)
    mcp_cache_ttl_seconds: int = Field(default=5, ge=0, exclude=True)

    # OCI CLI — applied to DEFAULT profile at startup (excluded from serialization)
    oci_cli_auth: Optional[str] = Field(default=None, exclude=True)
    oci_cli_tenancy: Optional[str] = Field(default=None, exclude=True)
    oci_cli_region: Optional[str] = Field(default=None, exclude=True)
    oci_cli_user: Optional[str] = Field(default=None, exclude=True)
    oci_cli_fingerprint: Optional[str] = Field(default=None, exclude=True)
    oci_cli_key_file: Optional[str] = Field(default=None, exclude=True)
    oci_cli_key_content: Optional[SecretStr] = Field(default=None, exclude=True)
    oci_cli_passphrase: Optional[SecretStr] = Field(default=None, exclude=True)
    oci_cli_security_token_file: Optional[str] = Field(default=None, exclude=True)
    genai_compartment_id: Optional[str] = Field(default=None, exclude=True)
    genai_region: Optional[str] = Field(default=None, exclude=True)

    @model_validator(mode="after")
    def _build_core_database_config(self) -> "Settings":
        """Create the CORE database config from AIO_DB_* environment settings."""
        self.db_wallet_location = os.environ.get("DB_WALLET_LOCATION") or self.db_wallet_location
        pool_size_env = os.environ.get("DB_POOL_SIZE")
        if pool_size_env:
            try:
                self.db_pool_size = int(pool_size_env)
            except ValueError as exc:
                raise ValueError("DB_POOL_SIZE must be an integer") from exc
            if self.db_pool_size < 1:
                raise ValueError("DB_POOL_SIZE must be at least 1")

        if any([self.db_username, self.db_password, self.db_dsn]):
            self.database_configs = [_make_core_database_config(self)]
        return self

    @model_validator(mode="after")
    def _warn_removed_authentication_settings(self) -> "Settings":
        removed = []
        if self.api_key is not None:
            removed.append("AIO_API_KEY")
        if self.admin_password is not None:
            removed.append("AIO_ADMIN_PASSWORD")
        if removed:
            warnings.warn(
                f"Deprecated authentication settings are ignored and unused: {', '.join(removed)}. "
                "Remove them from the environment.",
                UserWarning,
                stacklevel=2,
            )
        return self

    @property
    def auth_mode(self) -> Literal["local_users", "oidc"]:
        """Derive the credential authority from OIDC configuration."""
        oidc_values = (
            self.oidc_issuer,
            self.oidc_discovery_url,
            self.oidc_audience,
            self.oidc_required_scopes,
            self.oidc_admin_subject,
            self.oidc_public_server_url,
        )
        return "oidc" if any(oidc_values) else "local_users"

    @property
    def effective_oidc_discovery_url(self) -> str:
        """Return the effective provider metadata endpoint."""
        if self.oidc_discovery_url:
            return self.oidc_discovery_url
        issuer = (self.oidc_issuer or "").rstrip("/")
        return f"{issuer}/.well-known/openid-configuration" if issuer else ""


def _make_core_database_config(app_settings: Settings) -> DatabaseConfig:
    return DatabaseConfig(
        alias="CORE",
        username=app_settings.db_username,
        password=app_settings.db_password,
        dsn=app_settings.db_dsn,
        wallet_password=app_settings.db_wallet_password,
        wallet_location=app_settings.db_wallet_location,
    )


settings = Settings()


def _validate_core_database_settings(app_settings: Settings) -> None:
    missing_checks = (
        ("AIO_DB_USERNAME", not app_settings.db_username),
        (
            "AIO_DB_PASSWORD",
            app_settings.db_password is None or not app_settings.db_password.get_secret_value(),
        ),
        ("AIO_DB_DSN", not app_settings.db_dsn),
    )
    missing = [name for name, is_missing in missing_checks if is_missing]
    if missing:
        raise CoreDatabaseConfigurationError(f"CORE database configuration is incomplete; missing {', '.join(missing)}")


def require_core_database_config(app_settings: Settings = settings) -> DatabaseConfig:
    """Return the deployment-owned CORE config or raise a sanitized error."""
    _validate_core_database_settings(app_settings)
    core = _make_core_database_config(app_settings)
    non_core = [config for config in app_settings.database_configs if config.alias.upper() != "CORE"]
    app_settings.database_configs = [core, *non_core]
    return core


def validate_auth_authority_configuration(app_settings: Settings = settings) -> None:
    """Validate settings required to persist the authentication authority."""
    _validate_core_database_settings(app_settings)
    if app_settings.auth_mode == "local_users":
        return
    issuer = app_settings.oidc_issuer
    required_fields = {
        "AIO_OIDC_ISSUER": issuer,
        "AIO_OIDC_ADMIN_SUBJECT": app_settings.oidc_admin_subject,
    }
    missing = [name for name, value in required_fields.items() if not value]
    if missing:
        raise CoreDatabaseConfigurationError(f"OIDC configuration is incomplete; missing {', '.join(missing)}")
    if app_settings.env not in {"dev", "test"} and issuer and not issuer.startswith("https://"):
        raise CoreDatabaseConfigurationError("AIO_OIDC_ISSUER must use HTTPS")


def validate_auth_configuration(app_settings: Settings = settings) -> None:
    """Validate the selected authentication runtime without exposing secrets."""
    validate_auth_authority_configuration(app_settings)
    if app_settings.auth_session_idle_seconds > app_settings.auth_session_absolute_seconds:
        raise CoreDatabaseConfigurationError(
            "AIO_AUTH_SESSION_IDLE_SECONDS must not exceed AIO_AUTH_SESSION_ABSOLUTE_SECONDS"
        )
    oidc_required_fields = {
        "AIO_OIDC_AUDIENCE": app_settings.oidc_audience,
        "AIO_OIDC_REQUIRED_SCOPES": app_settings.oidc_required_scopes,
        "AIO_OIDC_PUBLIC_SERVER_URL": app_settings.oidc_public_server_url,
    }
    if app_settings.auth_mode == "local_users":
        return

    oidc_missing = [name for name, value in oidc_required_fields.items() if not value]
    if oidc_missing:
        raise CoreDatabaseConfigurationError(f"OIDC configuration is incomplete; missing {', '.join(oidc_missing)}")
    if app_settings.env not in {"dev", "test"}:
        if app_settings.oidc_discovery_url and not app_settings.oidc_discovery_url.startswith("https://"):
            raise CoreDatabaseConfigurationError("AIO_OIDC_DISCOVERY_URL must use HTTPS")
        if app_settings.oidc_public_server_url and not app_settings.oidc_public_server_url.startswith("https://"):
            raise CoreDatabaseConfigurationError("AIO_OIDC_PUBLIC_SERVER_URL must use HTTPS")


# ---------------------------------------------------------------------------
# Per-client settings store
# ---------------------------------------------------------------------------
_PROTECTED_CLIENTS = frozenset(("CONFIGURED", "FACTORY", "server"))
_client_store: OrderedDict[str, ClientSettings] = OrderedDict()
_client_store_lock = threading.Lock()
_settings_lock = asyncio.Lock()


def _ensure_capacity() -> None:
    """Evict the least-recently-used entry (never protected clients) when the store is full."""
    while len(_client_store) >= settings.max_clients:
        for key in _client_store:
            if key not in _PROTECTED_CLIENTS:
                del _client_store[key]
                break
        else:
            break  # only protected clients remain — nothing to evict


def _apply_default_ll_model(cs: ClientSettings) -> None:
    """Set ll_model to the first enabled+available language model when unset."""
    if cs.ll_model.provider is not None or cs.ll_model.id is not None:
        return
    for cfg in settings.model_configs:
        if cfg.type == "ll" and cfg.enabled and cfg.status == "available":
            cs.ll_model.provider = cfg.provider
            cs.ll_model.id = cfg.id
            if cfg.max_input_tokens is not None:
                cs.ll_model.max_input_tokens = cfg.max_input_tokens
            if cfg.max_tokens is not None:
                cs.ll_model.max_tokens = cfg.max_tokens
            break


def resolve_client(client: str) -> ClientSettings:
    """Return the ClientSettings for a client, creating from defaults if needed.

    The ``"CONFIGURED"`` client always returns the global ``settings.client_settings``
    singleton so that startup-time mutations (e.g. OCI profile auto-detection) are
    visible to callers without an extra copy.  All other clients get an isolated
    fork cached in ``_client_store``.
    """
    if client == "CONFIGURED":
        return settings.client_settings
    with _client_store_lock:
        if client in _client_store:
            _client_store.move_to_end(client)
        else:
            _ensure_capacity()
            _client_store[client] = settings.client_settings.model_copy(deep=True)
            _client_store[client].client = client
            _apply_default_ll_model(_client_store[client])
        return _client_store[client]
