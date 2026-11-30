"""Every request gets a correlatable id, and every log line inside it carries one.

Without this, "tenant X says their 14:00 exports are missing" cannot be
traced from a receiver response to a log line to a queue entry -- there is
nothing anywhere that says two log lines are about the same request.
"""

from __future__ import annotations

import json
import logging
import re

import pytest
from django.http import HttpResponse

from accounts.models import Role
from audit.models import AuditEvent
from common.logging import JsonFormatter
from common.request_id import RequestIdMiddleware

pytestmark = pytest.mark.django_db

HEX32 = re.compile(r"^[0-9a-f]{32}$")


def test_a_response_echoes_the_request_id_it_was_given(client):
    response = client.get("/api/v1/health", HTTP_X_REQUEST_ID="abc-123")
    assert response["X-Request-ID"] == "abc-123"


def test_a_request_without_an_id_is_minted_one(client):
    response = client.get("/api/v1/health")
    assert HEX32.match(response["X-Request-ID"]), response["X-Request-ID"]


def test_an_oversized_or_unsafe_id_is_replaced(client):
    """300 characters is well past the 128-char ceiling, and unsafe to echo
    verbatim into a header or a Redis stream field regardless of length."""
    oversized = "x" * 300
    response = client.get("/api/v1/health", HTTP_X_REQUEST_ID=oversized)
    assert response["X-Request-ID"] != oversized
    assert HEX32.match(response["X-Request-ID"]), response["X-Request-ID"]


class _CapturingHandler(logging.Handler):
    """Formats each record immediately, inside `emit` -- the contextvar the
    formatter reads is only set for the duration of the middleware call, so
    formatting has to happen while that call is still on the stack, not
    afterwards against a stored `LogRecord`."""

    def __init__(self, formatter: logging.Formatter) -> None:
        super().__init__()
        self.setFormatter(formatter)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


def test_log_records_inside_a_request_carry_the_id():
    logger = logging.getLogger("test_request_ids.demo")
    handler = _CapturingHandler(JsonFormatter())
    logger.addHandler(handler)
    logger.setLevel(logging.WARNING)
    try:

        def get_response(request):
            logger.warning("something worth a WARNING happened")
            return HttpResponse("ok")

        middleware = RequestIdMiddleware(get_response)
        request = HttpRequestStub(headers={"X-Request-ID": "rid-for-log-lines"})
        middleware(request)
    finally:
        logger.removeHandler(handler)

    assert handler.lines, "the view under test did not log anything"
    payload = json.loads(handler.lines[-1])
    assert payload["request_id"] == "rid-for-log-lines"


def test_audit_record_picks_up_the_middlewares_request_id(client, tenant_a, make_user, make_member):
    """Plan 024's `audit.record` records `request_id=None` until this
    middleware exists; once it does, every audit row should carry the id of
    the request that produced it, not just the requests that set it directly.
    """
    user = make_user("owner@acme.example")
    make_member(user, tenant_a, Role.OWNER)
    client.force_login(user)

    response = client.patch(
        "/api/v1/orgs/acme/settings/policy",
        data={"min_group_size": 4},
        content_type="application/json",
        HTTP_X_REQUEST_ID="policy-change-rid",
    )
    assert response.status_code == 200

    event = AuditEvent.objects.get(tenant=tenant_a, action="policy.changed")
    assert event.request_id == "policy-change-rid"


class HttpRequestStub:
    """The minimum `RequestIdMiddleware` needs: a `.headers` mapping it can
    read `X-Request-ID` from. Using Django's real `HttpRequest` would work
    too, but this keeps the unit test independent of request-factory setup.
    """

    def __init__(self, headers: dict[str, str]) -> None:
        self.headers = headers
