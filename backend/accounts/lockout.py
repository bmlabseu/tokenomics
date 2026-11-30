"""Per-email failed-login backoff, on top of the IP-based `auth` throttle.

DRF's `ScopedRateThrottle` on the `auth` scope catches one attacker hammering
many accounts from one address. It cannot catch credential stuffing against
one account from many addresses -- that needs a counter keyed by the
*target*, not the *source*, which is what this is.
"""

from __future__ import annotations

import time

from django.core.cache import cache

# The 5th failure locks for a minute; every failure after that doubles the
# lockout, capped at an hour, so a sustained attack never re-opens the door
# by outlasting a single fixed window.
FREE_ATTEMPTS = 5
BASE_LOCKOUT_SECONDS = 60
MAX_LOCKOUT_SECONDS = 3600
# How long a failure count is remembered at all. Longer than the maximum
# lockout, so a state entry never expires mid-lockout.
COUNTER_TTL_SECONDS = MAX_LOCKOUT_SECONDS * 2


def _key(email: str) -> str:
    return f"login_lockout:{email.strip().lower()}"


def locked_out(email: str) -> tuple[bool, int]:
    """(locked, seconds until the caller may try again)."""
    state = cache.get(_key(email))
    if not state:
        return False, 0
    _failures, locked_until = state
    remaining = locked_until - time.time()
    if remaining <= 0:
        return False, 0
    return True, int(remaining) + 1


def record_failure(email: str) -> None:
    key = _key(email)
    failures, _ = cache.get(key) or (0, 0.0)
    failures += 1

    locked_until = 0.0
    if failures >= FREE_ATTEMPTS:
        doublings = failures - FREE_ATTEMPTS
        lockout_seconds = min(BASE_LOCKOUT_SECONDS * (2**doublings), MAX_LOCKOUT_SECONDS)
        locked_until = time.time() + lockout_seconds

    cache.set(key, (failures, locked_until), timeout=COUNTER_TTL_SECONDS)


def record_success(email: str) -> None:
    """A successful login clears the slate -- the next mistyped password
    starts counting from zero, not from wherever an old streak left off."""
    cache.delete(_key(email))
