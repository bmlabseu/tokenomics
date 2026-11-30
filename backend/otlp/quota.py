"""Per-tenant admission control.

The argument for terminating OTLP in our own app: auth, tenancy and quota are
one decision against the database that holds the subscription.
"""

from __future__ import annotations

import asyncio
import logging
import time

from asgiref.sync import sync_to_async
from django.core.cache import cache

from otlp.queue import client

logger = logging.getLogger(__name__)

# Refilling token bucket, evaluated in Lua so check-and-decrement is atomic.
# Two callers on two web workers must not both see the last token.
_BUCKET_LUA = """
local key = KEYS[1]
local rate = tonumber(ARGV[1])
local burst = tonumber(ARGV[2])
local now = tonumber(ARGV[3])
local cost = tonumber(ARGV[4])

local state = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(state[1])
local ts = tonumber(state[2])

if tokens == nil then
  tokens = burst
  ts = now
end

tokens = math.min(burst, tokens + (now - ts) * rate)

local allowed = 0
if tokens >= cost then
  tokens = tokens - cost
  allowed = 1
end

redis.call('HMSET', key, 'tokens', tokens, 'ts', now)
redis.call('EXPIRE', key, 3600)

return {allowed, tokens}
"""

# A safety valve against a runaway loop, not metering: tripping it during honest
# work loses data, which is worse than the overage.
DEFAULT_EXPORTS_PER_SECOND = 50
DEFAULT_BURST = 3000

_script = None

# A fire-and-forget task with no other reference is eligible for garbage
# collection mid-run -- asyncio only guarantees a scheduled task keeps
# running while something holds it. This is that something.
_background_tasks: set[asyncio.Task] = set()


async def check(tenant_id: int, signal: str) -> tuple[bool, int]:
    """Return (allowed, retry_after_seconds)."""
    global _script
    redis = client()
    if _script is None:
        _script = redis.register_script(_BUCKET_LUA)

    # _limits() now reads BillingSubscription on a cache miss (see its own
    # docstring) -- a real ORM query, and this is an async view. Calling it
    # inline would raise SynchronousOnlyOperation the moment the 5-minute
    # cache entry expires; sync_to_async hands that one query to a worker
    # thread the way Django's own async ORM guidance prescribes.
    rate, burst = await sync_to_async(_limits, thread_sensitive=True)(tenant_id)
    try:
        allowed, remaining = await _script(
            keys=[f"quota:{tenant_id}"],
            args=[rate, burst, time.time(), 1],
        )
    except Exception:
        # Fail open: the queue-depth check in queue.publish is the real backstop.
        logger.warning("Quota check failed for tenant %s, admitting", tenant_id, exc_info=True)
        return True, 0

    if allowed:
        return True, 0
    return False, max(1, int((1 - remaining) / rate))


def _limits(tenant_id: int) -> tuple[int, int]:
    """Per-tenant limits, cached off the subscription record.

    A tenant with no `BillingSubscription` row -- every self-hosted
    deployment, and any tenant before its first invoice -- keeps the
    safety-valve default. This is not a fallback to be tightened later: it is
    the permanent behaviour for a build that never installs billing, which
    must never be throttled by the absence of a plan it was never asked to
    have (docs/commercial-model.md).
    """
    cached = cache.get(f"quota_limits:{tenant_id}")
    if cached:
        return cached

    limits = (DEFAULT_EXPORTS_PER_SECOND, DEFAULT_BURST)
    # Imported here, not at module scope: billing.models imports
    # DEFAULT_EXPORTS_PER_SECOND/DEFAULT_BURST from this module for its own
    # plan defaults, and a top-level import back would be a cycle.
    from billing.models import BillingSubscription

    subscription = (
        BillingSubscription.objects.select_related("plan").filter(tenant_id=tenant_id).first()
    )
    if subscription is not None:
        if subscription.status == BillingSubscription.Status.CANCELLED:
            # Suspension is a status, not a plan. The overlay used to express
            # it by swapping in a zero-limit plan because this function read
            # only the plan; checking the status here makes the state itself
            # authoritative. past_due stays admitted -- the 14-day grace is
            # the commercial model's promise, and read-only starts only when
            # the lifecycle command cancels.
            limits = (0, 0)
        else:
            limits = (subscription.plan.exports_per_second, subscription.plan.burst)

    cache.set(f"quota_limits:{tenant_id}", limits, 300)
    return limits


def observe(tenant_id: int, signal: str, *, accepted: int, rejected: int, seconds: float) -> None:
    """Ingest volume for billing and rollout health. Fire and forget.

    `client()` is the async Redis client `otlp.queue` shares with `check()`,
    and every caller is itself an async view (`otlp.views`) that does not
    await this. Scheduling the real work as a task is what makes "fire and
    forget" true rather than aspirational: calling `pipe.execute()` inline
    here built the pipeline and immediately discarded the coroutine that
    would have sent it, so it silently never executed and not one
    `ingest_stats` counter was ever written -- caught only because the
    container end-to-end test in `backend/tests/agent_e2e` is the first
    thing to exercise this path against a real, unmocked event loop and
    surface the "coroutine was never awaited" warning.
    """
    task = asyncio.ensure_future(
        _observe(tenant_id, signal, accepted=accepted, rejected=rejected, seconds=seconds)
    )
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _observe(
    tenant_id: int, signal: str, *, accepted: int, rejected: int, seconds: float
) -> None:
    try:
        redis = client()
        bucket = time.strftime("%Y%m%d%H", time.gmtime())
        pipe = redis.pipeline(transaction=False)
        key = f"ingest_stats:{tenant_id}:{bucket}"
        pipe.hincrby(key, f"{signal}_accepted", accepted)
        pipe.hincrby(key, f"{signal}_rejected", rejected)
        pipe.hincrby(key, f"{signal}_exports", 1)
        pipe.expire(key, 172800)
        await pipe.execute()
    except Exception:  # noqa: S110
        # Hot path: a Redis blip must not fail an already-accepted export, and
        # logging per occurrence would amplify one outage into a log flood.
        pass
