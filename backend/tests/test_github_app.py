"""GitHub App JWT and installation-token exchange, against a mock transport.

No PyJWT and no network: `app_jwt` is verified against a public key derived
from the same freshly generated RSA private key it signed with, and
`installation_token` runs against `httpx.MockTransport` -- the same pattern
`test_litellm.py`'s `Recorder` uses.
"""

from __future__ import annotations

import base64
import functools
import json

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from django.core.cache import cache

from vcs import github_app
from vcs.models import Installation

pytestmark = pytest.mark.django_db


@pytest.fixture
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(autouse=True)
def app_configured(settings, rsa_key):
    pem = rsa_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    settings.GITHUB_APP_ID = "123456"
    settings.GITHUB_APP_SLUG = "tokenomics-test"
    settings.GITHUB_APP_PRIVATE_KEY = pem
    cache.clear()
    yield
    cache.clear()


def _b64url_decode(segment: str) -> bytes:
    padded = segment + "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(padded)


def test_app_jwt_verifies_with_the_public_key_and_names_the_app(rsa_key):
    token = github_app.app_jwt(now=1_700_000_000)

    header_b64, claims_b64, signature_b64 = token.split(".")
    claims = json.loads(_b64url_decode(claims_b64))
    assert claims["iss"] == "123456"
    assert claims["iat"] < 1_700_000_000 < claims["exp"]

    signing_input = f"{header_b64}.{claims_b64}".encode()
    signature = _b64url_decode(signature_b64)
    # Raises if the signature does not verify -- the assertion is that this
    # call does not raise.
    rsa_key.public_key().verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())


def test_app_jwt_raises_when_not_configured(settings):
    settings.GITHUB_APP_ID = ""
    settings.GITHUB_APP_PRIVATE_KEY = ""

    with pytest.raises(github_app.GitHubAppNotConfigured):
        github_app.app_jwt()


def test_installation_token_reads_the_mocked_exchange():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/app/installations/999/access_tokens"
        assert request.headers["Authorization"].startswith("Bearer ")
        return httpx.Response(
            201, json={"token": "ghs_mocked", "expires_at": "2026-01-01T00:05:00Z"}
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))

    token, expires_at = github_app.installation_token("999", http=client)

    assert token == "ghs_mocked"
    assert expires_at.year == 2026


def test_client_for_installation_caches_the_token(monkeypatch, make_tenant):
    tenant = make_tenant("acme")
    installation = Installation.objects.create(
        tenant=tenant,
        provider=Installation.Provider.GITHUB,
        external_id="999",
        credentials_encrypted=b"",
        webhook_secret_encrypted=b"",
    )

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            201, json={"token": "ghs_mocked", "expires_at": "2099-01-01T00:05:00Z"}
        )

    monkeypatch.setattr(
        httpx,
        "Client",
        functools.partial(httpx.Client, transport=httpx.MockTransport(handler)),
    )

    first = github_app.client_for_installation(installation)
    second = github_app.client_for_installation(installation)

    assert first.token == second.token == "ghs_mocked"
    # The second call is served from the shared cache -- one exchange only.
    assert len(calls) == 1
