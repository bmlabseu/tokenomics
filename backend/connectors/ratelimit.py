"""Outbound token bucket, shared across processes via Redis.

Paces a *first* fetch and nothing else. Backfill and restatement replay from
`vcs.staging`, so the limiter never has to be clever about avoiding a re-fetch:
the pipeline simply does not make one.
"""

from __future__ import annotations

import logging
import time

import redis
from django.conf import settings

logger = logging.getLogger(__name__)

# Check-and-decrement must be atomic, or two workers both spend the last token.
# The wait is computed here too, so the caller does no token arithmetic.
_BUCKET_LUA = """
local key = KEYS[1]
local rate = tonumber(ARGV[1])
local burst = tonumber(ARGV[2])
local now = tonumber(ARGV[3])

local state = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(state[1])
local ts = tonumber(state[2])

if tokens == nil then
  tokens = burst
  ts = now
end

tokens = math.min(burst, tokens + (now - ts) * rate)

local wait_ms = 0
if tokens >= 1 then
  tokens = tokens - 1
else
  wait_ms = math.ceil((1 - tokens) * 1000 / rate)
end

redis.call('HMSET', key, 'tokens', tokens, 'ts', now)
redis.call('EXPIRE', key, 3600)

return wait_ms
"""

_client: redis.Redis | None = None
_script = None


class RateLimitTimeout(Exception):
    """No token became available within the caller's budget."""


def acquire(key: str, *, rate_per_second: float, burst: float, timeout: float = 120.0) -> None:
    """Block until one token is available, or raise RateLimitTimeout."""
    deadline = time.monotonic() + timeout

    while True:
        wait_ms = _spend(key, rate_per_second, burst)
        if wait_ms == 0:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RateLimitTimeout(key)
        time.sleep(min(max(wait_ms / 1000, 0.05), remaining))


def _spend(key: str, rate: float, burst: float) -> float:
    """Milliseconds to wait before retrying; 0 when a token was taken."""
    global _client, _script
    try:
        if _client is None:
            _client = redis.Redis.from_url(settings.REDIS_URL)
            _script = _client.register_script(_BUCKET_LUA)
        return float(_script(keys=[key], args=[rate, burst, time.time()]))
    except Exception:
        # Failing open here would hand the vendor a 429 storm instead. A local
        # sleep is the safe degradation: slow, but never over the limit.
        logger.warning("Rate limiter unavailable for %s, pacing locally", key, exc_info=True)
        time.sleep(1.0 / rate)
        return 0.0
