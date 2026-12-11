"""Configure OCI IAM trust and the dedicated Agent Memory runtime account."""

import json
import os
import re
from urllib.parse import urlsplit, urlunsplit

import oracledb

from .security import MemorySecurityConfig

_CREDENTIAL_NAME = "OCI_IAM_DOMAIN_DB_CRED$"
_USERNAME = re.compile(r"[A-Z][A-Z0-9_]{0,29}", re.ASCII)


async def _identity_settings(conn: oracledb.AsyncConnection) -> tuple[str, dict]:
    async with conn.cursor() as cursor:
        await cursor.execute(
            "SELECT name, value FROM v$parameter "
            "WHERE name IN ('identity_provider_type', 'identity_provider_oauth_config')"
        )
        values = dict(await cursor.fetchall())
    return (values.get("identity_provider_type") or "NONE").upper(), json.loads(
        values.get("identity_provider_oauth_config") or "{}"
    )


async def configure_memory_database(
    conn: oracledb.AsyncConnection | None, security: MemorySecurityConfig, schema_owner: str | None
) -> None:
    """Reconcile an explicitly configured ADB without replacing another provider."""
    if conn is None:
        raise RuntimeError("Agent Memory database setup requires an ADMIN connection")
    if not schema_owner:
        raise RuntimeError("Agent Memory requires a schema owner")
    app_id = os.environ.pop("AIO_MEMORY_OCI_DB_APP_ID", "")
    client_id = os.environ.pop("AIO_MEMORY_OCI_DB_CLIENT_ID", "")
    client_secret = os.environ.pop("AIO_MEMORY_OCI_DB_CLIENT_SECRET", "")
    if not (app_id and client_id and client_secret):
        raise RuntimeError("Agent Memory setup requires the database resource registration credentials")
    runtime_user = security.runtime_username.upper()
    runtime_password = security.runtime_password.get_secret_value()
    if not _USERNAME.fullmatch(runtime_user) or any(c in runtime_password for c in ('"', "\r", "\n", "\x00")):
        raise ValueError("Invalid Agent Memory runtime database credentials")
    endpoint = urlsplit(security.token_endpoint)
    domain = urlunsplit((endpoint.scheme, endpoint.netloc, "", "", ""))
    provider, config = await _identity_settings(conn)
    if provider != "NONE" and (
        provider != "OCI_IAM"
        or config.get("app_id") != app_id
        or str(config.get("domain_url", "")).rstrip("/") != domain
    ):
        raise RuntimeError("The database is configured for a different identity provider or resource application")
    try:
        async with conn.cursor() as cursor:
            await cursor.execute(
                "SELECT username FROM user_credentials WHERE credential_name = :credential",
                credential=_CREDENTIAL_NAME,
            )
            existing = await cursor.fetchone()
            if existing is not None and existing[0] != client_id:
                raise RuntimeError("The existing database IAM credential belongs to a different client")
            if existing is None:
                await cursor.callproc(
                    "DBMS_CLOUD.CREATE_CREDENTIAL",
                    keyword_parameters={
                        "credential_name": _CREDENTIAL_NAME,
                        "username": client_id,
                        "password": client_secret,
                    },
                )
            if provider == "NONE":
                await cursor.execute(
                    """
                    BEGIN
                      DBMS_CLOUD_ADMIN.ENABLE_EXTERNAL_AUTHENTICATION(
                        type => 'OCI_IAM',
                        params => JSON_OBJECT('app_id' VALUE :app_id, 'domain_url' VALUE :domain)
                      );
                    END;
                    """,
                    app_id=app_id,
                    domain=domain,
                )
            await cursor.execute("SELECT 1 FROM dba_users WHERE username = :username", username=runtime_user)
            if await cursor.fetchone() is None:
                await cursor.execute(f'CREATE USER "{runtime_user}" IDENTIFIED BY "{runtime_password}"')
            await cursor.execute(f'GRANT CREATE SESSION, CREATE END USER SECURITY CONTEXT TO "{runtime_user}"')
            await cursor.execute(
                """
                SELECT (
                    (SELECT COUNT(*) FROM dba_tab_privs WHERE grantee = :username)
                    + (SELECT COUNT(*) FROM dba_role_privs WHERE grantee = :username)
                    + (SELECT COUNT(*) FROM dba_sys_privs WHERE grantee = :username
                        AND privilege NOT IN ('CREATE SESSION', 'CREATE END USER SECURITY CONTEXT'))
                ) FROM dual
                """,
                username=runtime_user,
            )
            privileges = await cursor.fetchone()
            if privileges is None or privileges[0]:
                raise RuntimeError("Agent Memory requires a runtime account without extra database privileges")
            if conn.username.upper() != schema_owner.upper():
                owner = oracledb.enquote_name(schema_owner.upper())
                await cursor.execute(f"GRANT CREATE END USER TO {owner}")
                await cursor.execute(f"GRANT SELECT ON SYS.DBA_END_USERS TO {owner}")
    except oracledb.Error as exc:
        code = getattr(exc.args[0], "full_code", "database error") if exc.args else "database error"
        raise RuntimeError(f"Agent Memory database setup failed ({code})") from None
