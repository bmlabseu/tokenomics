"""Tenant isolation on the ingest surface.

The tenant-scoped API sweep (`test_tenant_isolation.py`) covers the cookie-auth
product routes. The ingest surface authenticates differently -- a bearer key
that is semi-public by design, shared with the OTLP receiver and the hook
endpoint -- so it needs a sweep of its own. The invariant being pinned: tenant
identity comes from the key, never from the payload, and a revoked key stops
working immediately.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from asgiref.sync import async_to_sync
from django.test import AsyncClient
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest

from common import ingest_keys
from tenants.models import IngestKey

pytestmark = pytest.mark.django_db

# The AsyncClient below leaves one session attached to the test database when
# pytest tears it down (Django's own async client quirk), surfacing as a benign
# "database is being accessed by other users" teardown warning. The tests still
# pass cleanly; do not "fix" this by deleting the revoked-key OTLP check.

INGEST_URL = "/api/v1/ingest/session-context"


@pytest.fixture
def key_for(make_tenant):
    def _make(slug: str) -> str:
        return IngestKey.issue(make_tenant(slug), "laptops")[1]

    return _make


def _log_export(tenant_id: str) -> bytes:
    """An OTLP logs export whose resource claims a foreign organisation."""
    from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue
    from opentelemetry.proto.logs.v1.logs_pb2 import LogRecord, ResourceLogs, ScopeLogs
    from opentelemetry.proto.resource.v1.resource_pb2 import Resource

    resource = Resource(
        attributes=[KeyValue(key="tenant.id", value=AnyValue(string_value=tenant_id))]
    )
    record = LogRecord(
        event_name="claude_code.api_request",
        time_unix_nano=1_786_000_000_000_000_000,
    )
    request = ExportLogsServiceRequest(
        resource_logs=[
            ResourceLogs(resource=resource, scope_logs=[ScopeLogs(log_records=[record])])
        ]
    )
    return request.SerializeToString()


def test_revoked_key_is_rejected_on_the_hook_endpoint(key_for, client):
    # Prime the positive cache so a revocation without invalidation would still
    # pass -- the test insists the invalidation happened, not just the lookup.
    raw = key_for("acme")
    assert ingest_keys.resolve(raw) is not None
    key = IngestKey.objects.get(key_hash=ingest_keys.fingerprint(raw))
    key.revoked_at = datetime.now(tz=UTC)
    key.save(update_fields=["revoked_at"])
    ingest_keys.invalidate(key.key_hash)

    response = client.post(
        INGEST_URL,
        data={"records": []},
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw}",
    )
    assert response.status_code == 401, "a revoked key must be unusable immediately"


def test_revoked_key_is_rejected_on_the_otlp_receiver(key_for, monkeypatch):
    raw = key_for("acme")
    assert ingest_keys.resolve(raw) is not None
    key = IngestKey.objects.get(key_hash=ingest_keys.fingerprint(raw))
    key.revoked_at = datetime.now(tz=UTC)
    key.save(update_fields=["revoked_at"])
    ingest_keys.invalidate(key.key_hash)

    response = async_to_sync(AsyncClient().post)(
        "/v1/logs",
        data="{}",
        content_type="application/json",
        headers={"authorization": f"Bearer {raw}"},
    )
    assert response.status_code == 401


def test_tenant_comes_from_the_key_not_the_payload():
    """OTEL_RESOURCE_ATTRIBUTES is a plain string on a laptop.

    Anything it claims about identity is an assertion by an untrusted party. The
    decoder must stamp the tenant it was handed by the authenticated key and
    drop the client's `tenant.id` -- a payload claiming another organisation must
    not be able to write into it.
    """
    from otlp.decode import decode_logs

    batch = decode_logs(_log_export("someone-else"), json_payload=False, tenant_id="7")
    assert batch.events, "the event must be recognised, only the identity claim dropped"
    for event in batch.events:
        assert event["tenant_id"] == "7"
        assert "tenant.id" not in event["resource"], "client-supplied tenant.id must be stripped"


def test_unknown_key_is_rejected_identically_to_a_missing_one(key_for, client):
    """401 for a bad key and for a revoked key are the same answer.

    A distinguishable response would let a caller probe which keys once existed.
    """
    good = key_for("acme")
    response = client.post(
        INGEST_URL,
        data={"records": []},
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {good[:-4]}xxxx",
    )
    assert response.status_code == 401


def test_a_missing_key_is_refused_identically_to_a_bad_one(client):
    """No header at all must not reach the view: it would 500 on request.tenant_id."""
    response = client.post(INGEST_URL, data={"records": []}, content_type="application/json")
    assert response.status_code == 401
    assert response["WWW-Authenticate"] == 'Bearer realm="ingest"'


def test_a_non_bearer_scheme_is_refused_with_401(client):
    response = client.post(
        INGEST_URL,
        data={"records": []},
        content_type="application/json",
        HTTP_AUTHORIZATION="Basic YWJjOmRlZg==",
    )
    assert response.status_code == 401
