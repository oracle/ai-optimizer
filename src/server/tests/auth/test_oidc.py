"""OIDC access-token authentication tests."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.exceptions import PyJWKClientError

from server.app.auth import oidc, repository
from server.app.auth.models import AuthUser, RequestCredential
from server.app.auth.service import AuthenticationError

pytestmark = pytest.mark.unit

_ISSUER = "https://issuer.example.test"
_AUDIENCE = "https://optimizer.example.test/"


def _user() -> AuthUser:
    now = datetime.now(UTC)
    return AuthUser(
        user_id=repository.ADMIN_USER_ID,
        username="Admin",
        auth_source="oidc",
        issuer="https://issuer.example.test",
        subject="admin-subject",
        role="admin",
        status="active",
        created=now,
        updated=now,
    )


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def unrelated_signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _token_claims(**overrides) -> dict:
    now = datetime.now(UTC)
    claims = {
        "iss": _ISSUER,
        "aud": _AUDIENCE,
        "sub": "admin-subject",
        "iat": now - timedelta(seconds=1),
        "exp": now + timedelta(minutes=5),
        "scope": "openid profile",
        "preferred_username": "admin@example.test",
    }
    claims.update(overrides)
    return claims


def _real_jwt_authenticator(monkeypatch, verification_key):
    authenticator = oidc.OIDCAuthenticator(f"{_ISSUER}/jwks")
    monkeypatch.setattr(
        authenticator._jwk_client,
        "get_signing_key_from_jwt",
        lambda _token: SimpleNamespace(key=verification_key),
    )
    monkeypatch.setattr(oidc.settings, "oidc_issuer", _ISSUER)
    monkeypatch.setattr(oidc.settings, "oidc_audience", _AUDIENCE)
    monkeypatch.setattr(oidc.settings, "oidc_required_scopes", ["openid"])
    resolve_user = AsyncMock(return_value=_user())
    monkeypatch.setattr(oidc.repository, "resolve_oidc_user", resolve_user)
    return authenticator, resolve_user


async def _assert_token_rejected(authenticator, resolve_user, token: str) -> None:
    with pytest.raises(AuthenticationError):
        await authenticator.authenticate(RequestCredential(kind="bearer", value=token))
    resolve_user.assert_not_awaited()


async def test_oidc_discovery_url_is_independent_from_token_issuer(monkeypatch):
    response = Mock()
    response.json.return_value = {
        "issuer": "https://identity.oraclecloud.com/",
        "jwks_uri": "https://idcs-example.identity.oraclecloud.com/admin/v1/SigningCert/jwk",
    }

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, url):
            assert url == ("https://idcs-example.identity.oraclecloud.com/.well-known/openid-configuration")
            return response

    register = Mock()
    monkeypatch.setattr(oidc.settings, "oidc_issuer", "https://identity.oraclecloud.com/")
    monkeypatch.setattr(
        oidc.settings,
        "oidc_discovery_url",
        "https://idcs-example.identity.oraclecloud.com/.well-known/openid-configuration",
    )
    monkeypatch.setattr(oidc.httpx, "AsyncClient", lambda **_kwargs: Client())
    monkeypatch.setattr(oidc, "register_authenticator", register)

    await oidc.initialize_oidc_authenticator()

    response.raise_for_status.assert_called_once_with()
    register.assert_called_once()


async def test_oidc_discovery_url_defaults_to_token_issuer(monkeypatch):
    response = Mock()
    response.json.return_value = {
        "issuer": "https://issuer.example.test",
        "jwks_uri": "https://issuer.example.test/jwks",
    }

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, url):
            assert url == "https://issuer.example.test/.well-known/openid-configuration"
            return response

    monkeypatch.setattr(oidc.settings, "oidc_issuer", "https://issuer.example.test")
    monkeypatch.setattr(oidc.settings, "oidc_discovery_url", None)
    monkeypatch.setattr(oidc.httpx, "AsyncClient", lambda **_kwargs: Client())

    assert await oidc.discover_oidc_jwks_uri() == "https://issuer.example.test/jwks"


async def test_oidc_authenticator_validates_scopes_and_resolves_principal(monkeypatch):
    authenticator = oidc.OIDCAuthenticator("https://issuer.example.test/jwks")
    monkeypatch.setattr(
        authenticator._jwk_client,
        "get_signing_key_from_jwt",
        lambda _token: SimpleNamespace(key="public-key"),
    )
    monkeypatch.setattr(
        oidc.jwt,
        "decode",
        lambda *_args, **_kwargs: {
            "iss": "https://issuer.example.test",
            "sub": "admin-subject",
            "scope": "openid profile",
            "preferred_username": "admin@example.test",
        },
    )
    monkeypatch.setattr(oidc.settings, "oidc_required_scopes", ["openid"])
    monkeypatch.setattr(oidc.repository, "resolve_oidc_user", AsyncMock(return_value=_user()))

    principal = await authenticator.authenticate(RequestCredential(kind="bearer", value="signed.jwt.token"))

    assert principal.user_id == repository.ADMIN_USER_ID
    assert principal.roles == frozenset({"admin"})
    assert principal.scopes == frozenset({"openid", "profile"})


async def test_oidc_authenticator_accepts_valid_signed_access_token(monkeypatch, signing_key):
    authenticator, resolve_user = _real_jwt_authenticator(monkeypatch, signing_key.public_key())
    token = oidc.jwt.encode(_token_claims(), signing_key, algorithm="RS256", headers={"kid": "current"})

    principal = await authenticator.authenticate(RequestCredential(kind="bearer", value=token))

    assert principal.user_id == repository.ADMIN_USER_ID
    assert principal.subject == "admin-subject"
    resolve_user.assert_awaited_once()


@pytest.mark.parametrize(
    ("group_claim", "expected_group", "diagnostic"),
    [
        ({}, "Memory Test", "present=False expected_group_member=False"),
        ({"group": ["Other Group"]}, "Memory Test", "present=True expected_group_member=False"),
        ({"group": ["MEMORY TEST"]}, "Memory Test", "present=True expected_group_member=True"),
        ({"group": ["MEMORY TEST"]}, None, None),
    ],
)
async def test_oidc_diagnostic_reports_only_group_booleans(
    monkeypatch, signing_key, caplog, group_claim, expected_group, diagnostic
):
    authenticator, _ = _real_jwt_authenticator(monkeypatch, signing_key.public_key())
    monkeypatch.setattr(oidc.settings, "oidc_group_diagnostic", expected_group)
    token = oidc.jwt.encode(_token_claims(**group_claim), signing_key, algorithm="RS256", headers={"kid": "current"})

    with caplog.at_level("INFO", logger=oidc.__name__):
        await authenticator.authenticate(RequestCredential(kind="bearer", value=token))

    assert caplog.messages == ([f"OIDC group diagnostic {diagnostic}"] if diagnostic else [])


async def test_oidc_authenticator_rejects_token_signed_by_untrusted_key(
    monkeypatch,
    signing_key,
    unrelated_signing_key,
):
    authenticator, resolve_user = _real_jwt_authenticator(monkeypatch, signing_key.public_key())
    token = oidc.jwt.encode(
        _token_claims(),
        unrelated_signing_key,
        algorithm="RS256",
        headers={"kid": "untrusted-domain"},
    )

    await _assert_token_rejected(authenticator, resolve_user, token)


@pytest.mark.parametrize(
    ("claim", "value"),
    [
        pytest.param("iss", "https://other-issuer.example.test", id="wrong-issuer"),
        pytest.param("aud", "https://other-api.example.test/", id="wrong-audience"),
        pytest.param("exp", datetime.now(UTC) - timedelta(minutes=1), id="expired"),
        pytest.param("iat", datetime.now(UTC) + timedelta(minutes=5), id="future-issued"),
    ],
)
async def test_oidc_authenticator_rejects_invalid_registered_claim(
    monkeypatch,
    signing_key,
    claim,
    value,
):
    authenticator, resolve_user = _real_jwt_authenticator(monkeypatch, signing_key.public_key())
    token = oidc.jwt.encode(
        _token_claims(**{claim: value}),
        signing_key,
        algorithm="RS256",
        headers={"kid": "current"},
    )

    await _assert_token_rejected(authenticator, resolve_user, token)


@pytest.mark.parametrize("claim", ["exp", "iat", "iss", "sub"])
async def test_oidc_authenticator_rejects_missing_required_claim(monkeypatch, signing_key, claim):
    authenticator, resolve_user = _real_jwt_authenticator(monkeypatch, signing_key.public_key())
    claims = _token_claims()
    del claims[claim]
    token = oidc.jwt.encode(claims, signing_key, algorithm="RS256", headers={"kid": "current"})

    await _assert_token_rejected(authenticator, resolve_user, token)


async def test_oidc_authenticator_rejects_disallowed_symmetric_algorithm(monkeypatch):
    shared_secret = "a-long-shared-secret-that-must-not-be-trusted"
    authenticator, resolve_user = _real_jwt_authenticator(monkeypatch, shared_secret)
    token = oidc.jwt.encode(_token_claims(), shared_secret, algorithm="HS256", headers={"kid": "symmetric"})

    await _assert_token_rejected(authenticator, resolve_user, token)


async def test_oidc_authenticator_rejects_unknown_signing_key(monkeypatch):
    authenticator, resolve_user = _real_jwt_authenticator(monkeypatch, "unused")
    monkeypatch.setattr(
        authenticator._jwk_client,
        "get_signing_key_from_jwt",
        Mock(side_effect=PyJWKClientError("Unable to find a signing key that matches: unknown")),
    )

    await _assert_token_rejected(authenticator, resolve_user, "token.with.unknown-kid")


async def test_oidc_authenticator_rejects_missing_scope(monkeypatch):
    authenticator = oidc.OIDCAuthenticator("https://issuer.example.test/jwks")
    monkeypatch.setattr(
        authenticator._jwk_client,
        "get_signing_key_from_jwt",
        lambda _token: SimpleNamespace(key="public-key"),
    )
    monkeypatch.setattr(
        oidc.jwt,
        "decode",
        lambda *_args, **_kwargs: {"iss": "https://issuer.example.test", "sub": "member", "scope": "openid"},
    )
    monkeypatch.setattr(oidc.settings, "oidc_required_scopes", ["openid", "profile"])

    with pytest.raises(AuthenticationError):
        await authenticator.authenticate(RequestCredential(kind="bearer", value="signed.jwt.token"))


async def test_oidc_authenticator_rejects_wrong_profile_claim_type(monkeypatch):
    authenticator = oidc.OIDCAuthenticator("https://issuer.example.test/jwks")
    monkeypatch.setattr(
        authenticator._jwk_client,
        "get_signing_key_from_jwt",
        lambda _token: SimpleNamespace(key="public-key"),
    )
    monkeypatch.setattr(
        oidc.jwt,
        "decode",
        lambda *_args, **_kwargs: {
            "iss": "https://issuer.example.test",
            "sub": "member",
            "scope": "openid",
            "email": ["not", "a", "string"],
        },
    )
    monkeypatch.setattr(oidc.settings, "oidc_required_scopes", ["openid"])

    with pytest.raises(AuthenticationError):
        await authenticator.authenticate(RequestCredential(kind="bearer", value="signed.jwt.token"))
