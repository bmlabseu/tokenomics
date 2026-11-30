"""`/metrics` exists, counts real exports, can be turned off, and the writer
serves its own copy on its own port.

The two failure modes that cost a paying tenant money -- the writer dropping
batches and the Redis queue backing up -- used to produce only log lines
nobody was tailing. These pin the scrape surface that lets an operator alert
on them instead.
"""

from __future__ import annotations

import urllib.request

import pytest
from asgiref.sync import async_to_sync
from django.test import AsyncClient, override_settings
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.logs.v1.logs_pb2 import LogRecord, ResourceLogs, ScopeLogs

from common.logging import scrub_event
from common.metrics import start_metrics_server

pytestmark = pytest.mark.django_db


def _metric_value(body: str, family: str, **labels: str) -> float:
    """Read one sample's value out of Prometheus text exposition format.

    Matches on label *presence*, not position -- prometheus_client's label
    ordering is an implementation detail this test should not pin.
    """
    for line in body.splitlines():
        if not line.startswith(family + "{"):
            continue
        if all(f'{key}="{value}"' in line for key, value in labels.items()):
            return float(line.rsplit(" ", 1)[1])
    return 0.0


def test_metrics_endpoint_serves_prometheus_text(client):
    response = client.get("/metrics")
    assert response.status_code == 200
    body = response.content.decode()
    assert "# TYPE tokenomics_otlp_exports_total counter" in body


def test_metrics_can_be_disabled(client):
    with override_settings(METRICS_ENABLED=False):
        response = client.get("/metrics")
    assert response.status_code == 404


def _log_export() -> bytes:
    request = ExportLogsServiceRequest(
        resource_logs=[
            ResourceLogs(
                scope_logs=[
                    ScopeLogs(
                        log_records=[
                            LogRecord(event_name="claude_code.api_request", time_unix_nano=1)
                        ]
                    )
                ]
            )
        ]
    )
    return request.SerializeToString()


def test_an_export_increments_the_export_counter(client, monkeypatch):
    from otlp import views

    async def fake_aresolve(_raw):
        return 7

    async def fake_publish(_stream, records):
        return len(records)

    monkeypatch.setattr(views.ingest_keys, "aresolve", fake_aresolve)
    monkeypatch.setattr(views.queue, "publish", fake_publish)

    before = _metric_value(
        client.get("/metrics").content.decode(),
        "tokenomics_otlp_exports_total",
        signal="logs",
        outcome="accepted",
    )

    response = async_to_sync(AsyncClient().post)(
        "/v1/logs",
        data=_log_export(),
        content_type="application/x-protobuf",
        headers={"authorization": "Bearer al_key"},
    )
    assert response.status_code == 200

    after = _metric_value(
        client.get("/metrics").content.decode(),
        "tokenomics_otlp_exports_total",
        signal="logs",
        outcome="accepted",
    )
    assert after == before + 1


def test_writer_exposes_its_metrics_port():
    """`port=0` binds an OS-assigned free port -- what this test uses to avoid
    clashing with a fixed one; `WRITER_METRICS_PORT == 0` (a different thing,
    handled by the management command) is how a deployment disables it."""
    port = start_metrics_server(0)
    assert port != 0

    with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5) as response:
        body = response.read().decode()
    assert "tokenomics_writer_rows_total" in body


def test_sentry_events_are_scrubbed():
    event = {
        "message": "failed for user victor@example.com",
        "exception": {
            "values": [{"value": "auth header was Bearer sk-ant-abcdefghijklmnop, rejected"}]
        },
    }

    scrubbed = scrub_event(event, {})

    assert "victor@example.com" not in scrubbed["message"]
    assert "<email>" in scrubbed["message"]
    exc_value = scrubbed["exception"]["values"][0]["value"]
    assert "sk-ant-abcdefghijklmnop" not in exc_value
    assert "<anthropic-key>" in exc_value
