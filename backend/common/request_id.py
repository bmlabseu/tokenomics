"""Correlates one request across every log line it produces, end to end.

Without this, "tenant X says their 14:00 exports are missing" cannot be
traced from a receiver 503 to a queue entry to a writer flush -- there is
nothing in any of the three log lines that says they are the same request.
The contextvars here are read by `common.logging.JsonFormatter` (every log
line), by `otlp.queue.publish` (carried into the stream entry as `rid`), and
by the writer (read back out of the entry) -- one id follows the request from
the receiver through Redis to ClickHouse.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Awaitable, Callable
from contextvars import ContextVar

from asgiref.sync import iscoroutinefunction, markcoroutinefunction
from django.http import HttpRequest, HttpResponse

# Conservative on purpose: this value is echoed into a response header and
# copied into a Redis stream field, so anything permissive here is a header-
# injection or oversized-field surface, not just a cosmetic id.
_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

# Set by RequestIdMiddleware for the lifetime of one request. Read by
# common.logging.JsonFormatter (every log line) and otlp.queue.publish (the
# stream entry). Default None so code outside a request (a management
# command, a Celery task) sees "no id" rather than a stale one.
request_id: ContextVar[str | None] = ContextVar("request_id", default=None)

# Set once the OTLP receiver resolves the ingest key to a tenant. Not set by
# the middleware itself: at that point the request has not been authenticated
# yet, and the accounts session/API-key path already logs tenant_id via
# `extra=` where it matters -- this contextvar exists specifically so the
# high-traffic OTLP path gets it into every log line for free.
tenant_id: ContextVar[str | None] = ContextVar("tenant_id", default=None)


def _resolve(raw: str | None) -> str:
    """Accept a caller-supplied id if it looks safe, else mint one.

    A proxy in front (nginx, a customer's own gateway) may already mint an
    X-Request-ID; accepting it lets a customer quote the id they saw in their
    own logs rather than one only we know about.
    """
    if raw and _SAFE_ID.match(raw):
        return raw
    return uuid.uuid4().hex


class RequestIdMiddleware:
    """Reads/mints X-Request-ID, publishes it via a contextvar, echoes it back.

    Written in Django's documented dual sync/async shape rather than a plain
    synchronous class: this is inserted first in MIDDLEWARE, ahead of every
    other middleware, so wrapping it in a sync-to-async adapter would force
    every request -- including the async OTLP receiver views, which exist
    specifically to avoid holding a worker thread for a Redis round trip --
    through a thread-pool hop on its way in and out.
    """

    def __init__(
        self, get_response: Callable[[HttpRequest], HttpResponse | Awaitable[HttpResponse]]
    ) -> None:
        self.get_response = get_response
        if iscoroutinefunction(get_response):
            markcoroutinefunction(self)

    def __call__(self, request: HttpRequest):
        if iscoroutinefunction(self):
            return self.__acall__(request)
        return self._process_sync(request)

    def _process_sync(self, request: HttpRequest) -> HttpResponse:
        rid = _resolve(request.headers.get("X-Request-ID"))
        request.request_id = rid
        token = request_id.set(rid)
        try:
            response = self.get_response(request)
        finally:
            request_id.reset(token)
        response["X-Request-ID"] = rid
        return response

    async def __acall__(self, request: HttpRequest) -> HttpResponse:
        rid = _resolve(request.headers.get("X-Request-ID"))
        request.request_id = rid
        token = request_id.set(rid)
        try:
            response = await self.get_response(request)
        finally:
            request_id.reset(token)
        response["X-Request-ID"] = rid
        return response
