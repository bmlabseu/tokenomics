"""CI end-to-end smoke: one synthetic OTLP export must become a billed fact.

The compose job proves the edge does not swallow OTLP; it does not prove that a
batch which the receiver accepts ever reaches `fact_api_request`. The rollup
chain and the metric-vs-event dual path have both silently broken in ways that
kept every dashboard green-to-the-eye while facts stopped landing. This command
mints a tenant and key, posts a real protobuf `claude_code.token.usage` metric
export, waits for the writer, and then asks ClickHouse whether the derived cost
landed with the expected value. It exits non-zero on any shortfall.

Run from inside the compose network (the receiver is `web:8000` there), with
the same environment the web process has. It is a management command, not a
`scripts/` file, precisely so it ships in the image -- see the Dockerfile,
which copies only backend/, agent/ and clickhouse/.
"""

from __future__ import annotations

import os
import time
import uuid
from datetime import UTC, datetime

import httpx
from django.core.management.base import BaseCommand, CommandError

# The one API request a real install should price: Opus 5 input at the published
# rate. Kept independent of the pytest suite's fixtures so a drift in either
# place fails here or there, not nowhere.
MODEL = "claude-opus-5[1m]"
INPUT_TOKENS = 1000
WAIT_SECONDS = 90


class Command(BaseCommand):
    help = "Prove a synthetic OTLP export lands as a correctly priced fact."

    def handle(self, *args, **options) -> None:
        from tenants.models import IngestKey, Tenant

        tenant = Tenant.objects.create(slug=f"ci-{uuid.uuid4().hex[:8]}", name="CI smoke")
        _, raw_key = IngestKey.issue(tenant, "ci-smoke")

        response = httpx.post(
            f"{os.environ.get('TOKENOMICS_CI_API', 'http://web:8000')}/v1/metrics",
            content=build_export().SerializeToString(),
            headers={
                "Content-Type": "application/x-protobuf",
                "Authorization": f"Bearer {raw_key}",
            },
            timeout=30.0,
        )
        if response.status_code != 200:
            raise CommandError(f"receiver answered {response.status_code}")

        deadline = time.monotonic() + WAIT_SECONDS
        got = 0
        while time.monotonic() < deadline:
            got = _fact_cost(str(tenant.pk), MODEL)
            if got:
                break
            time.sleep(5)

        if not got:
            raise CommandError("no fact_api_request row landed before the deadline")
        expected = _derive_expected()
        if got != expected:
            raise CommandError(f"fact cost {got} micros != expected {expected}")
        self.stdout.write(self.style.SUCCESS(f"smoke OK: derived cost {got} micros landed"))


def build_export():
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
        ExportMetricsServiceRequest,
    )
    from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue
    from opentelemetry.proto.metrics.v1.metrics_pb2 import (
        Metric,
        NumberDataPoint,
        ResourceMetrics,
        ScopeMetrics,
        Sum,
    )
    from opentelemetry.proto.resource.v1.resource_pb2 import Resource

    now_ns = int(time.time() * 1e9)
    point = NumberDataPoint(
        time_unix_nano=now_ns,
        as_int=INPUT_TOKENS,
        attributes=[
            KeyValue(key="type", value=AnyValue(string_value="input")),
            KeyValue(key="model", value=AnyValue(string_value=MODEL)),
            KeyValue(key="session.id", value=AnyValue(string_value=str(uuid.uuid4()))),
            KeyValue(key="user.email", value=AnyValue(string_value="ci@example.test")),
        ],
    )
    metric = Metric(
        name="claude_code.token.usage",
        sum=Sum(data_points=[point], aggregation_temporality=1),  # delta
    )
    return ExportMetricsServiceRequest(
        resource_metrics=[
            ResourceMetrics(
                resource=Resource(),
                scope_metrics=[ScopeMetrics(metrics=[metric])],
            )
        ]
    )


def _fact_cost(tenant_id: str, model: str) -> int:
    from analytics.guard import TenantQuery

    rows = TenantQuery(tenant_id).run(
        "SELECT sum(cost_usd_derived_micros) AS total "
        "FROM v_fact_billable(tenant_id = {tenant_id:String}) "
        "WHERE tenant_id = {tenant_id:String} AND model = {model:String}",
        {"model": model},
    )
    return int(rows[0]["total"]) if rows and rows[0]["total"] is not None else 0


def _derive_expected() -> int:
    from pricing.lookup import cost_micros
    from pricing.models import TokenType

    # Priced on the day the export was made, the same way the writer prices it.
    micros, missing = cost_micros(
        "anthropic", MODEL, {TokenType.INPUT: INPUT_TOKENS}, datetime.now(UTC).date()
    )
    if missing:
        raise CommandError(f"{MODEL} has no seeded input price")
    return micros
