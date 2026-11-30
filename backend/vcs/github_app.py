"""GitHub App authentication: App JWT, installation tokens, no PyJWT.

A GitHub App signs a short-lived JWT with its own RSA private key and trades
it for a per-installation access token; the installation token, not the JWT,
is what every REST call after this module actually uses. `cryptography` is
already a runtime dependency (it backs Fernet in `connectors.secrets`), and an
RS256 JWT is nothing more than
`base64url(header) + "." + base64url(claims) + "." + base64url(signature)`, so
adding PyJWT for three lines of encoding is not a dependency this hook -- or
this app -- needs to carry.
"""

from __future__ import annotations

import base64
import json
import time
from datetime import datetime, timedelta

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from django.conf import settings
from django.core.cache import cache

from vcs.providers.github import API_ROOT, GitHubClient

# Installation tokens live an hour; refreshed with five minutes of slack so a
# long-running collector never has one expire mid-call.
TOKEN_CACHE_SLACK = timedelta(minutes=5)

# GitHub rejects a JWT whose `iat` is in the future if clocks disagree even by
# a few seconds, and whose `exp` is more than 10 minutes out. 60s of backdating
# and a 9-minute lifetime both give slack without pushing on that ceiling.
IAT_SKEW_SECONDS = 60
JWT_LIFETIME_SECONDS = 9 * 60


class GitHubAppNotConfigured(Exception):
    """GITHUB_APP_ID / GITHUB_APP_PRIVATE_KEY are not set on this server."""


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _private_key():
    # `.env` files and shell exports routinely mangle a PEM's real newlines
    # into the two literal characters "\" and "n"; a key stored that way fails
    # to parse with no hint why it will not load unless this is undone first.
    pem = settings.GITHUB_APP_PRIVATE_KEY.replace("\\n", "\n").encode()
    return serialization.load_pem_private_key(pem, password=None)


def app_jwt(now: int | None = None) -> str:
    if not settings.GITHUB_APP_ID or not settings.GITHUB_APP_PRIVATE_KEY:
        raise GitHubAppNotConfigured("GITHUB_APP_ID / GITHUB_APP_PRIVATE_KEY are not set")

    now = int(time.time()) if now is None else now
    header = {"alg": "RS256", "typ": "JWT"}
    claims = {
        "iat": now - IAT_SKEW_SECONDS,
        "exp": now + JWT_LIFETIME_SECONDS,
        "iss": settings.GITHUB_APP_ID,
    }
    signing_input = f"{_b64url(json.dumps(header).encode())}.{_b64url(json.dumps(claims).encode())}"
    signature = _private_key().sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input}.{_b64url(signature)}"


def installation_token(
    installation_id: str, *, http: httpx.Client | None = None
) -> tuple[str, datetime]:
    """Exchange the App JWT for a token scoped to one installation.

    Never cached here -- `client_for_installation` owns the cache, keyed by
    our own installation pk rather than GitHub's, so a stale row after a
    `rotate-secret` or a re-install cannot serve the wrong installation's
    token.
    """
    client = http or httpx.Client(timeout=30.0)
    response = client.post(
        f"{API_ROOT}/app/installations/{installation_id}/access_tokens",
        headers={
            "Authorization": f"Bearer {app_jwt()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    response.raise_for_status()
    body = response.json()
    expires_at = datetime.fromisoformat(body["expires_at"].replace("Z", "+00:00"))
    return body["token"], expires_at


def client_for_installation(installation) -> GitHubClient:
    """A `GitHubClient` authenticated as the installation, refreshing as needed.

    Cached in the shared Django cache (Redis) rather than in-process: the API
    is served by several worker processes, and without a shared cache each one
    would mint its own installation token on its own schedule, multiplying
    calls to `access_tokens` for no benefit.
    """
    cache_key = f"gh_inst_token:{installation.pk}"
    cached = cache.get(cache_key)
    if cached is not None:
        return GitHubClient(cached, connection_id=installation.pk)

    token, expires_at = installation_token(installation.external_id)
    ttl = (expires_at - datetime.now(expires_at.tzinfo) - TOKEN_CACHE_SLACK).total_seconds()
    cache.set(cache_key, token, max(ttl, 0))
    return GitHubClient(token, connection_id=installation.pk)
