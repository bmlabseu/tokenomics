"""Read-only API key authentication.

Separate key namespace from ingest keys (`al_read_` vs `al_ingest_`) so a leaked
dashboard credential cannot forge telemetry, and vice versa.
"""

from __future__ import annotations

import hashlib

from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import AuthenticationFailed

from accounts.models import ReadApiKey

# Matches the ingest-key cache this module's docstring compares itself to. A
# revoke does not wait this out -- `invalidate()` below deletes the cache
# entry the moment `ReadApiKey.revoke()` runs -- so this bound only matters
# for the case invalidate() cannot reach: a key that expires by the calendar
# while nobody calls revoke() on it. See `authenticate()`'s TTL comment.
POSITIVE_TTL = 60
NEGATIVE_TTL = 60


def invalidate(digest: str) -> None:
    """Evict a cached positive result. Called by `ReadApiKey.revoke()` so a
    revoke bites on the very next request rather than waiting out `POSITIVE_TTL`."""
    cache.delete(f"read_key:{digest}")


class ReadApiKeyPrincipal(AnonymousUser):
    """A non-human caller.

    DRF and Django both assume `request.user` supports the `AnonymousUser`
    interface -- `is_authenticated`, `is_anonymous`, permission lookups. A bare
    `None` breaks template rendering, the browsable API and any permission class
    that inspects the user, so subclass rather than invent a duck type.
    """

    def __init__(self, tenant_id: int, key_id: int) -> None:
        super().__init__()
        self.tenant_id = tenant_id
        self.key_id = key_id

    @property
    def is_authenticated(self) -> bool:
        return True

    def __str__(self) -> str:
        return f"read-api-key:{self.key_id}"


class ReadApiKeyAuthentication(BaseAuthentication):
    keyword = "Bearer"

    def authenticate(self, request):
        header = request.headers.get("Authorization", "")
        if not header.startswith(f"{self.keyword} "):
            return None

        raw = header.removeprefix(f"{self.keyword} ").strip()
        if not raw.startswith(ReadApiKey.PREFIX):
            # Not ours. Let another authenticator (or none) handle it, rather
            # than failing the request and masking an ingest-key misroute.
            return None

        digest = hashlib.sha256(raw.encode()).hexdigest()
        cache_key = f"read_key:{digest}"
        cached = cache.get(cache_key)

        if cached is None:
            now = timezone.now()
            try:
                key = ReadApiKey.objects.only("id", "tenant_id", "expires_at").get(
                    Q(expires_at__isnull=True) | Q(expires_at__gt=now),
                    key_hash=digest,
                    revoked_at__isnull=True,
                )
            except ReadApiKey.DoesNotExist:
                cache.set(cache_key, False, NEGATIVE_TTL)
                raise AuthenticationFailed("Invalid API key") from None
            cached = (key.tenant_id, key.id)
            # Bounded by the key's own expiry, not just POSITIVE_TTL: a cached
            # positive result must never outlive the row that authorised it,
            # or an already-expired key would keep authenticating for up to
            # POSITIVE_TTL past its calendar expiry.
            ttl = POSITIVE_TTL
            if key.expires_at is not None:
                ttl = min(ttl, max(1, int((key.expires_at - now).total_seconds())))
            cache.set(cache_key, cached, ttl)
            # Best-effort, and deliberately not on the cached path -- a
            # last-used timestamp is not worth a write per request.
            ReadApiKey.objects.filter(pk=key.id).update(last_used_at=now)
        elif cached is False:
            raise AuthenticationFailed("Invalid API key")

        tenant_id, key_id = cached
        request.api_key_tenant_id = tenant_id
        return (ReadApiKeyPrincipal(tenant_id, key_id), digest)

    def authenticate_header(self, request) -> str:
        return f'{self.keyword} realm="api"'
