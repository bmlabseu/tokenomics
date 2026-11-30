"""OTLP/HTTP receiver.

Plain async Django views, not DRF: the payload is binary protobuf and DRF's
sync stack would hold a worker for every Redis round trip.

Tenancy comes from the ingest key, never the payload -- OTEL_RESOURCE_ATTRIBUTES
is a file on a developer's laptop. Serves the standard /v1/{logs,metrics,traces}
paths so a customer can point OTEL_EXPORTER_OTLP_ENDPOINT straight at us.
"""

from __future__ import annotations

import gzip
import logging
import random
import time
import zlib

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceResponse
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
    ExportMetricsServiceResponse,
)
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceResponse

from common import ingest_keys
from common import request_id as request_ctx
from common.metrics import OTLP_EXPORTS_TOTAL, OTLP_RECORDS_TOTAL, OTLP_REQUEST_SECONDS
from otlp import decode, queue, quota

logger = logging.getLogger(__name__)
# Not `otlp.views` -- that logger is pinned to WARNING in LOGGING because
# per-request logging on the highest-traffic surface would drown everything
# else. This name exists so the sampled per-export line below can be turned
# up without turning up every warning-or-worse line this module already logs.
ingest_logger = logging.getLogger("otlp.ingest")

# An OTLP export from one CLI session is kilobytes. This ceiling is three orders
# of magnitude above the realistic maximum and exists only to stop a malformed
# or hostile client from buying unbounded memory with one request.
# Operator-tunable; see settings.OTLP_MAX_BODY_BYTES / OTLP_MAX_DECOMPRESSED_BYTES.
MAX_BODY_BYTES = settings.OTLP_MAX_BODY_BYTES
MAX_DECOMPRESSED_BYTES = settings.OTLP_MAX_DECOMPRESSED_BYTES

PROTOBUF = "application/x-protobuf"
JSON = "application/json"


def _unauthorized() -> HttpResponse:
    response = HttpResponse(status=401)
    response["WWW-Authenticate"] = 'Bearer realm="otlp"'
    return response


def _retry_later(seconds: int, status: int = 503) -> HttpResponse:
    """Signal a retryable failure.

    The OTLP HTTP exporter retries on 429, 502, 503 and 504 with backoff, and
    honours Retry-After. Returning a retryable status keeps the data in the
    laptop's buffer rather than dropping it, which matters because the CLI fails
    silently on export errors -- a 500 here would lose data with no trace.
    """
    response = HttpResponse(status=status)
    response["Retry-After"] = str(seconds)
    return response


def _read_body(request: HttpRequest) -> bytes | None:
    # Reject early from Content-Length when it is present and trustworthy: a
    # 4 GB compressed body must never be read into memory just to be measured.
    # The header is an assertion by the caller; the streamed read below is the
    # control, not this check.
    content_length = request.headers.get("Content-Length")
    if content_length and content_length.isdigit() and int(content_length) > MAX_BODY_BYTES:
        return None

    # Read one byte past the limit so an oversized body is detected without
    # loading it all into memory first. `request.body` buffers the whole thing
    # before the length check, which is the bomb this exists to prevent.
    body = request.read(MAX_BODY_BYTES + 1)
    if len(body) > MAX_BODY_BYTES:
        return None

    encoding = request.headers.get("Content-Encoding", "").lower()
    if encoding in ("gzip", "deflate"):
        return _decompress(body, encoding)
    return body


def _decompress(body: bytes, encoding: str) -> bytes | None:
    """Bounded decompression for gzip and deflate bodies.

    A 4 MB gzip body can expand to gigabytes; decompressing it whole before
    checking the size is the bomb. `unconsumed_tail` catches compressed input
    past the bound, and checking the output length again catches the case where
    `decompress(..., MAX_DECOMPRESSED_BYTES)` truncated silently.

    "deflate" is historically ambiguous: RFC 7230 says zlib-wrapped while some
    exporters send raw deflate. Trying both costs a second decompression only
    on the raw-deflate minority and removes a "why does this 413" class.
    """
    windows = (31,) if encoding == "gzip" else (15, -15)
    for window in windows:
        try:
            decompressor = zlib.decompressobj(window)
            out = decompressor.decompress(body, MAX_DECOMPRESSED_BYTES)
            if decompressor.unconsumed_tail or len(out) > MAX_DECOMPRESSED_BYTES:
                return None
            # `decompress` can stop at the limit with buffered input still
            # pending; the flush catches output that would arrive after. Skipped
            # when already at the ceiling: passing 0 to flush() is an error, and
            # an exact-fit body is valid.
            if len(out) < MAX_DECOMPRESSED_BYTES:
                out += decompressor.flush(MAX_DECOMPRESSED_BYTES - len(out))
            if len(out) > MAX_DECOMPRESSED_BYTES:
                return None
            return out
        except (zlib.error, gzip.BadGzipFile):
            continue
    return None


async def _handle(request: HttpRequest, signal: str) -> HttpResponse:
    started = time.monotonic()

    def done(response: HttpResponse, outcome: str) -> HttpResponse:
        OTLP_EXPORTS_TOTAL.labels(signal=signal, outcome=outcome).inc()
        OTLP_REQUEST_SECONDS.labels(signal=signal).observe(time.monotonic() - started)
        return response

    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return done(_unauthorized(), "unauthorized")

    tenant_id = await ingest_keys.aresolve(header.removeprefix("Bearer ").strip())
    if tenant_id is None:
        return done(_unauthorized(), "unauthorized")
    request_ctx.tenant_id.set(str(tenant_id))

    allowed, retry_after = await quota.check(tenant_id, signal)
    if not allowed:
        # 429 rather than a silent drop: the tenant is over plan, and their data
        # should wait in the laptop buffer while sales has a conversation, not
        # disappear.
        return done(_retry_later(retry_after, status=429), "over_quota")

    body = _read_body(request)
    if body is None:
        return done(HttpResponse(status=413), "rejected")

    content_type = request.headers.get("Content-Type", PROTOBUF).split(";")[0].strip()
    if content_type not in (PROTOBUF, JSON):
        return done(HttpResponse(status=415), "rejected")

    try:
        if signal == "logs":
            batch = decode.decode_logs(
                body, json_payload=content_type == JSON, tenant_id=str(tenant_id)
            )
            stream = queue.STREAM_EVENTS
            records = batch.events
            response_message = ExportLogsServiceResponse()
        elif signal == "traces":
            # Same events stream logs use, not a stream of its own: a span
            # that decodes to a Canonical (today, only Goose's
            # stream_response_from_provider) becomes exactly the same shape
            # of row an `.api_request` log event does, and the writer does
            # not care which wire signal a row arrived on.
            batch = decode.decode_traces(
                body, json_payload=content_type == JSON, tenant_id=str(tenant_id)
            )
            stream = queue.STREAM_EVENTS
            records = batch.events
            response_message = ExportTraceServiceResponse()
        else:
            batch = decode.decode_metrics(
                body, json_payload=content_type == JSON, tenant_id=str(tenant_id)
            )
            stream = queue.STREAM_METRICS
            records = batch.metrics
            response_message = ExportMetricsServiceResponse()
    except Exception:
        # A payload we cannot parse will never parse. Returning a retryable
        # status would make the client resend it forever.
        logger.warning("Undecodable %s payload from tenant %s", signal, tenant_id, exc_info=True)
        return done(HttpResponse(status=400), "rejected")

    try:
        await queue.publish(stream, records)
    except queue.QueueFull:
        logger.error("Ingest queue full, shedding %s for tenant %s", signal, tenant_id)
        return done(_retry_later(30), "shed")
    except Exception:
        logger.exception("Failed to enqueue %s for tenant %s", signal, tenant_id)
        return done(_retry_later(10), "shed")

    OTLP_RECORDS_TOTAL.labels(signal=signal, outcome="accepted").inc(len(records))
    if batch.rejected:
        OTLP_RECORDS_TOTAL.labels(signal=signal, outcome="rejected").inc(batch.rejected)
    if batch.ignored:
        OTLP_RECORDS_TOTAL.labels(signal=signal, outcome="ignored").inc(batch.ignored)
    if batch.redacted:
        OTLP_RECORDS_TOTAL.labels(signal=signal, outcome="redacted").inc(batch.redacted)

    quota.observe(
        tenant_id,
        signal,
        accepted=len(records),
        rejected=batch.rejected,
        seconds=time.monotonic() - started,
    )

    # Sampled, not per-request: `otlp.views` stays at WARNING because logging
    # every export on the highest-traffic surface would drown everything
    # else. `otlp.ingest` is a separate, unpinned logger name specifically so
    # an operator can turn this sample rate up without also turning on every
    # warning-or-worse line this module already emits.
    if random.random() < settings.OTLP_LOG_SAMPLE_RATE:  # noqa: S311 -- sampling, not crypto
        ingest_logger.info(
            "export",
            extra={
                "tenant_id": tenant_id,
                "signal": signal,
                "accepted": len(records),
                "rejected": batch.rejected,
            },
        )

    # OTLP partial success. Records we dropped -- another product's telemetry,
    # points with no timestamp -- are reported rather than hidden, so a
    # misconfigured fleet is visible to the customer's own tooling and not just
    # to us.
    if batch.rejected:
        partial = response_message.partial_success
        if signal == "logs":
            partial.rejected_log_records = batch.rejected
        elif signal == "traces":
            partial.rejected_spans = batch.rejected
        else:
            partial.rejected_data_points = batch.rejected
        partial.error_message = "records not recognised as coding-agent telemetry"

    return done(
        HttpResponse(
            response_message.SerializeToString(),
            content_type=PROTOBUF,
            status=200,
        ),
        "accepted",
    )


@csrf_exempt
@require_POST
async def logs(request: HttpRequest) -> HttpResponse:
    return await _handle(request, "logs")


@csrf_exempt
@require_POST
async def metrics(request: HttpRequest) -> HttpResponse:
    return await _handle(request, "metrics")


@csrf_exempt
@require_POST
async def traces(request: HttpRequest) -> HttpResponse:
    """Decodes spans through `decode.decode_traces`, same seam as logs.

    This used to accept, count and discard every span unconditionally
    (tracing is otherwise an order of magnitude more volume than events, and
    a bare 404 would make a CLI log an export failure on every flush for any
    tenant with it enabled). Goose's per-request cost is genuinely a trace
    span with nowhere else to live (`otlp.dialects.goose`), so spans are now
    decoded through the same dialect seam logs use; a span with no matching
    dialect is still counted and dropped exactly as before -- see
    `decode_traces`'s own docstring for why that is `rejected`, not silently
    ignored.
    """
    return await _handle(request, "traces")
