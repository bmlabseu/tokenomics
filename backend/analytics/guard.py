"""The single door to ClickHouse.

Tenant isolation enforced per-view by convention means every new endpoint is one
forgotten `.filter(tenant=...)` away from a cross-tenant leak, and the bug is
invisible until a customer sees another customer's numbers.

So there is exactly one way to run an analytical query, and it refuses to run
SQL that does not scope itself. A query that forgets tenant scoping fails in the
unit test that first executes it, not in production.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any

import clickhouse_connect
from django.conf import settings

logger = logging.getLogger(__name__)

# The bound-parameter form ClickHouse uses. Requiring the literal text means a
# query cannot satisfy the check by interpolating a tenant id into the string --
# which would be both a SQL-injection vector and untestable.
_TENANT_PARAM = re.compile(r"\{tenant_id:String\}")

# Cheap belt-and-braces against the failure this class exists to prevent.
_INTERPOLATION_SMELL = re.compile(r"tenant_id\s*=\s*['\"]?\s*(?:%s|\{\}|\+)")

# Queries that suppress objecting developers name this bound array.
_WITHHELD_PARAM = re.compile(r"\{withheld:Array\(String\)\}")

_SEMAPHORE_LUA = """
local key = KEYS[1]
local limit = tonumber(ARGV[1])
local ttl = tonumber(ARGV[2])
local current = tonumber(redis.call('GET', key) or '0')
if current >= limit then
  return 0
end
redis.call('INCR', key)
redis.call('EXPIRE', key, ttl)
return 1
"""


class TenantQueryBusy(Exception):
    """Too many concurrent analytical queries for one tenant."""


class UnscopedQuery(AssertionError):
    """A query reached the chokepoint without tenant scoping.

    Deliberately an AssertionError subclass: this is a programming error, it
    should never be caught, and it should fail loudly in CI.
    """


# Per-thread clients live here. `_client` stays as a process-wide override so a
# test can point every thread at a throwaway database; setting it back to None
# restores per-thread behaviour.
_local = threading.local()
_client = None


def _read_credentials() -> tuple[str, str]:
    """The least-privilege read user, when a deployment has provisioned one.

    Falls back to the writer credential: a self-hosted install that has not
    run the `docs/clickhouse-production.md` provisioning step must still
    serve reads, and the client-side settings below are the same either way
    -- the separate user buys defence in depth (a server-enforced ceiling
    that survives a bug in this module), not a different set of limits.
    """
    if settings.CLICKHOUSE_READ_USER:
        return settings.CLICKHOUSE_READ_USER, settings.CLICKHOUSE_READ_PASSWORD
    return settings.CLICKHOUSE_USER, settings.CLICKHOUSE_PASSWORD


def _build_client():
    username, password = _read_credentials()
    return clickhouse_connect.get_client(
        host=settings.CLICKHOUSE_HOST,
        port=settings.CLICKHOUSE_PORT,
        username=username,
        password=password,
        database=settings.CLICKHOUSE_DATABASE,
        settings={
            # Analytics queries are interactive. A runaway scan should fail
            # fast rather than hold a connection open behind a spinner.
            "max_execution_time": 30,
            # A query must not be able to raise these; the read-only
            # ClickHouse user should also have them pinned in a settings
            # profile so the server enforces them independently.
            "max_result_rows": 200_000,
            "max_bytes_to_read": 50 * 1024**3,
            "max_memory_usage": 8 * 1024**3,
            "readonly": 2,
        },
    )


def _clickhouse():
    """One client per thread.

    clickhouse-connect pins a session id to each client and rejects a second
    concurrent query on it. A process-wide client therefore works perfectly in
    sequential tests and fails as soon as a real browser loads a dashboard: the
    overview alone fetches the current and previous period at once, and
    whichever request loses the race returns 500. Sharing is the bug, so the
    driver's own advice is a client per thread, and DRF's sync views each own
    their worker thread for the life of a request.
    """
    if _client is not None:
        return _client
    client = getattr(_local, "client", None)
    if client is None:
        client = _local.client = _build_client()
    return client


class TenantQuery:
    """Runs one tenant's analytical queries, and nobody else's."""

    def __init__(self, tenant_id: str | int) -> None:
        self.tenant_id = str(tenant_id)

    def run(self, sql: str, params: dict[str, Any] | None = None) -> list[dict]:
        self._assert_scoped(sql)

        params = dict(params or {})
        # Injected here, not by the caller. A caller who passes their own
        # tenant_id can pass the wrong one; a caller who cannot pass it at all
        # cannot get it wrong.
        params["tenant_id"] = self.tenant_id

        # The same rule, for the same reason. Developers who objected to being
        # reported on individually are suppressed by a bound array, and a
        # caller who has to remember a suppression parameter is a caller who
        # will one day forget it -- with the failure being a name that should
        # not have been returned. Looked up only when the SQL asks for it, so a
        # query that names nobody pays nothing for the lookup.
        if _WITHHELD_PARAM.search(sql):
            from analytics.queries import withheld_developer_ids

            params["withheld"] = withheld_developer_ids(self.tenant_id)

        with self._slot():
            started = time.monotonic()
            result = _clickhouse().query(sql, parameters=params)
            elapsed = time.monotonic() - started

        if elapsed > 5.0:
            logger.warning(
                "Slow analytical query",
                extra={"tenant_id": self.tenant_id, "seconds": round(elapsed, 2)},
            )
        return list(result.named_results())

    @staticmethod
    def _assert_scoped(sql: str) -> None:
        if not _TENANT_PARAM.search(sql):
            raise UnscopedQuery(
                "Analytical SQL must filter on {tenant_id:String}. "
                "Every fact and dimension table leads its ORDER BY with tenant_id, "
                "so this is both a correctness and a performance requirement."
            )
        if _INTERPOLATION_SMELL.search(sql):
            raise UnscopedQuery("tenant_id must be a bound parameter, never interpolated.")

    def _slot(self):
        return _ConcurrencySlot(self.tenant_id)


class _ConcurrencySlot:
    """Bounds in-flight queries per tenant.

    The failure mode being guarded against is not abuse. It is one customer
    leaving a 400-day dashboard on auto-refresh and starving everyone else's
    ClickHouse.
    """

    TTL_SECONDS = 60

    def __init__(self, tenant_id: str) -> None:
        self.key = f"ch:inflight:{tenant_id}"
        self.acquired = False

    def __enter__(self):
        import redis

        self.redis = redis.from_url(settings.REDIS_URL)
        try:
            allowed = self.redis.eval(
                _SEMAPHORE_LUA,
                1,
                self.key,
                settings.ANALYTICS_MAX_CONCURRENT_PER_TENANT,
                self.TTL_SECONDS,
            )
        except Exception:
            # Failing open is the right trade: a Redis hiccup must not lock every
            # tenant out of their dashboard. ClickHouse's own limits above are
            # the backstop that actually protects the cluster.
            logger.warning("Concurrency slot unavailable, admitting", exc_info=True)
            return self

        if not allowed:
            raise TenantQueryBusy(self.key)
        self.acquired = True
        return self

    def __exit__(self, *exc) -> None:
        if self.acquired:
            try:
                self.redis.decr(self.key)
            except Exception:  # noqa: S110 -- see below
                # Deliberately silent. This runs in a finally-style exit path,
                # often while another exception is propagating, and logging here
                # would bury the real error. The EXPIRE above means a leaked
                # counter self-heals within a minute rather than wedging the
                # tenant forever.
                pass
        return None
