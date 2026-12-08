"""OCI IAM credentials for protected Agent Memory requests."""

import asyncio
import math
import re
from dataclasses import dataclass, field
from time import monotonic
from urllib.parse import urlsplit, urlunsplit

import httpx
import oracledb
from pydantic import SecretStr

from server.app.auth.models import AuthContext
from server.app.core.settings import Settings

OCI_IAM_ISSUER = "https://identity.oraclecloud.com/"
_GROUP_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.:-]{0,127}", re.ASCII)


@dataclass(frozen=True)
class MemorySecurityConfig:
    """The Server confidential client and password-authenticated runtime account."""

    group: str
    token_endpoint: str
    client_id: str
    client_secret: SecretStr = field(repr=False)
    scope: str
    runtime_username: str
    runtime_password: SecretStr = field(repr=False)

    @classmethod
    def from_settings(cls, settings: Settings) -> "MemorySecurityConfig | None":
        group = settings.memory_oci_group
        client_id = settings.memory_oci_client_id
        client_secret = settings.memory_oci_client_secret
        scope = settings.memory_oci_database_scope
        runtime_username = settings.memory_runtime_username
        runtime_password = settings.memory_runtime_password
        if not any((group, client_id, client_secret, scope, runtime_username, runtime_password)):
            return None
        if not (
            group
            and client_id
            and client_secret
            and scope
            and runtime_username
            and runtime_password
            and _GROUP_NAME.fullmatch(group)
            and settings.oidc_issuer == OCI_IAM_ISSUER
            and settings.oidc_discovery_url
        ):
            raise ValueError("Protected Agent Memory requires complete OCI IAM and runtime database settings")
        discovery = urlsplit(settings.oidc_discovery_url)
        if (
            discovery.scheme != "https"
            or not discovery.hostname
            or discovery.username is not None
            or discovery.password is not None
            or discovery.path != "/.well-known/openid-configuration"
            or discovery.query
            or discovery.fragment
        ):
            raise ValueError("Protected Agent Memory requires an HTTPS identity domain discovery URL")
        token_endpoint = urlunsplit(("https", discovery.netloc, "/oauth2/v1/token", "", ""))
        return cls(group, token_endpoint, client_id, client_secret, scope, runtime_username, runtime_password)


class MemorySecurityContextResolver:
    """Refresh one database token per process and bind each request's user token."""

    def __init__(self, config: MemorySecurityConfig) -> None:
        self._config = config
        self._lock = asyncio.Lock()
        self._token = ""
        self._refresh_at = 0.0

    async def _database_token(self) -> str:
        async with self._lock:
            if self._token and monotonic() < self._refresh_at:
                return self._token
            started = monotonic()
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.post(
                    self._config.token_endpoint,
                    auth=(self._config.client_id, self._config.client_secret.get_secret_value()),
                    data={"grant_type": "client_credentials", "scope": self._config.scope},
                )
            response.raise_for_status()
            payload = response.json()
            token, expires_in = payload["access_token"], payload["expires_in"]
            if (
                not isinstance(token, str)
                or not token
                or type(expires_in) not in (int, float)
                or expires_in <= 0
                or not math.isfinite(expires_in)
            ):
                raise RuntimeError("OCI IAM returned an invalid database token response")
            self._token = token
            self._refresh_at = started + expires_in - min(60, expires_in / 2)
            return token

    async def __call__(self, context: AuthContext) -> oracledb.EndUserSecurityContext | None:
        if context.principal.auth_source != "oidc" or not context.principal.subject or not context.credential.value:
            return None
        return oracledb.create_end_user_security_context(
            await self._database_token(), end_user_identity=context.credential.value
        )
