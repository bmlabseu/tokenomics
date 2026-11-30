"""Ingest key resolution, shared by the OTLP receiver and the hook endpoint.

One path for both: a second implementation is a second place for a revocation
to be missed.
"""

from __future__ import annotations

import hashlib

from asgiref.sync import sync_to_async
from django.core.cache import cache

# Long enough that a fleet of laptops exporting every few seconds does not turn
# into a database read per export; short enough that a revoked key stops working
# within a coffee break. Revocation in the UI should also delete the cache entry
# directly, making this a backstop rather than the mechanism.
POSITIVE_TTL = 300
# Negative results are cached too. Without this, a fleet still configured with a
# revoked key becomes a sustained database scan.
NEGATIVE_TTL = 60


def fingerprint(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode()).hexdigest()


def _lookup(digest: str) -> int | None:
    from tenants.models import IngestKey

    try:
        return IngestKey.objects.values_list("tenant_id", flat=True).get(
            key_hash=digest, revoked_at__isnull=True
        )
    except IngestKey.DoesNotExist:
        return None


def resolve(raw_key: str) -> int | None:
    """Return the tenant id for a raw key, or None if it is unusable."""
    digest = fingerprint(raw_key)
    cache_key = f"ingest_key:{digest}"

    cached = cache.get(cache_key)
    if cached is not None:
        return None if cached is False else cached

    tenant_id = _lookup(digest)
    cache.set(
        cache_key,
        tenant_id if tenant_id is not None else False,
        POSITIVE_TTL if tenant_id is not None else NEGATIVE_TTL,
    )
    return tenant_id


aresolve = sync_to_async(resolve, thread_sensitive=False)


def invalidate(raw_key_hash: str) -> None:
    """Call on revocation so a key stops working immediately."""
    cache.delete(f"ingest_key:{raw_key_hash}")
