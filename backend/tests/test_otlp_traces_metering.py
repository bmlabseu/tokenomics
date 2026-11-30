"""The traces endpoint decodes what it understands and discards the rest --
but never discards silently.

`otlp.decode.decode_traces` decodes spans through the same dialect seam
`decode_logs` uses (today, only Goose's `stream_response_from_provider` --
see `otlp.dialects.goose`). A span whose resource/scope no dialect
recognises is not decodable telemetry at all, the trace equivalent of an
unrecognised log event-name prefix, and is counted `rejected` rather than
silently accepted -- the one correct way to drop something is to count it,
so the same per-tenant quota gate and the same ingest stats that logs and
metrics use must see the volume, otherwise a fleet sending traces nothing
here understands is invisible to the operator who needs to notice.
"""

from __future__ import annotations

import pytest
from asgiref.sync import async_to_sync
from django.test import AsyncClient
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.trace.v1.trace_pb2 import ResourceSpans, ScopeSpans, Span

from tenants.models import IngestKey

pytestmark = pytest.mark.django_db


@pytest.fixture
def ingest_key(make_tenant):
    tenant = make_tenant("tracing-acme")
    _, raw = IngestKey.issue(tenant, "cli")
    return raw


def _export(spans: int) -> bytes:
    request = ExportTraceServiceRequest()
    resource = ResourceSpans(scope_spans=[ScopeSpans(spans=[Span() for _ in range(spans)])])
    request.resource_spans.append(resource)
    return request.SerializeToString()


def test_spans_from_an_unrecognised_exporter_are_acknowledged_but_counted_rejected(monkeypatch):
    observed = []

    def fake_observe(tenant_id, signal, **kwargs):
        observed.append((str(tenant_id), signal, kwargs))

    async def fake_aresolve(_raw):
        return 7

    from otlp import views

    monkeypatch.setattr(views.quota, "observe", fake_observe)
    monkeypatch.setattr(views.ingest_keys, "aresolve", fake_aresolve)

    response = async_to_sync(AsyncClient().post)(
        "/v1/traces",
        data=_export(3),
        content_type="application/x-protobuf",
        headers={"authorization": "Bearer al_key"},
    )
    # A 200 (not a 404 or 500) even though nothing was stored: a CLI must
    # never see an export failure just because this receiver has no dialect
    # for its spans, the same contract logs and metrics already give an
    # unrecognised event-name prefix.
    assert response.status_code == 200
    assert observed, "the discard must be metered"
    _tenant_id, signal, kwargs = observed[0]
    assert signal == "traces"
    assert kwargs["accepted"] == 0
    assert kwargs["rejected"] == 3


def test_traces_missing_key_still_401():
    response = async_to_sync(AsyncClient().post)(
        "/v1/traces", data=b"\x00", content_type="application/x-protobuf"
    )
    assert response.status_code == 401
