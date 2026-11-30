"""OTLP protobuf/JSON decoding.

We terminate OTLP ourselves rather than running a collector, so the ClickHouse
schema is ours and redaction happens per record. Claude Code, Codex, Cursor,
Copilot Chat, Gemini CLI and OpenCode already speak our shape -- an event name
in a known namespace, with the interesting facts as flat attributes -- and are
decoded directly. A few tools do not: `otlp.dialects` normalises those into
the same shape before the rest of this module ever sees them. Anything
neither path recognises is counted and dropped.
"""

from __future__ import annotations

import base64
import json
import logging
from dataclasses import dataclass, field

from google.protobuf import json_format
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.common.v1.common_pb2 import AnyValue

from otlp import dialects
from otlp.dialects import kvlist_to_dict

logger = logging.getLogger(__name__)

# Attributes carrying prompt text, assistant responses, tool arguments or raw
# API bodies. managed-settings.json leaves the flags that produce these unset,
# but a developer running outside MDM can turn them on, and then we would be
# holding source code and prompts we are not contracted to hold. Dropped here,
# at the boundary, so no downstream component ever sees them.
CONTENT_ATTRIBUTES = frozenset(
    {
        "prompt",
        "response",
        "tool_input",
        "tool_parameters",
        "full_command",
        "file_path",
        "error",
        "hook_definitions",
        "user_prompt",
    }
)

# Resource attributes a client may set that describe org structure. Anything
# not on this list is discarded rather than stored: OTEL_RESOURCE_ATTRIBUTES is
# a free-text field on a developer's machine, and an open-ended map is an
# unbounded cardinality risk and an unbounded PII risk at once.
ALLOWED_RESOURCE_ATTRIBUTES = frozenset(
    {
        "team.id",
        "department",
        "cost_center",
        "service.name",
        "service.version",
        "deployment.environment",
        "enduser.id",
        "pr.number",
        "repo.key",
    }
)

MAX_ATTRIBUTE_LENGTH = 512


@dataclass
class DecodedBatch:
    """Everything extracted from one export request."""

    events: list[dict] = field(default_factory=list)
    metrics: list[dict] = field(default_factory=list)
    rejected: int = 0
    # A record we understood and chose not to keep -- a dsh turn/start, a
    # tool/result with no error worth a row -- is not the same event as one we
    # could not place at all. Counting it as `rejected` would put it in the
    # OTLP partial-success count a customer's own tooling reads as "your
    # collector is misconfigured", which it is not.
    ignored: int = 0
    redacted: int = 0

    def __len__(self) -> int:
        return len(self.events) + len(self.metrics)


def _any_value(value: AnyValue) -> str:
    """Flatten an OTLP AnyValue to a string.

    Everything lands in a Map(String, String) in ClickHouse. Typed columns are
    derived downstream by materialised view, where the cast is explicit and one
    bad value cannot poison an entire insert batch.
    """
    kind = value.WhichOneof("value")
    if kind == "string_value":
        return value.string_value
    if kind == "int_value":
        return str(value.int_value)
    if kind == "double_value":
        return repr(value.double_value)
    if kind == "bool_value":
        return "true" if value.bool_value else "false"
    if kind == "bytes_value":
        return value.bytes_value.hex()
    if kind in ("array_value", "kvlist_value"):
        return json_format.MessageToJson(value, indent=None)
    return ""


def _attributes(pairs, *, allowlist=None) -> tuple[dict[str, str], int]:
    out: dict[str, str] = {}
    redacted = 0
    for pair in pairs:
        key = pair.key
        if key in CONTENT_ATTRIBUTES:
            redacted += 1
            continue
        if allowlist is not None and key not in allowlist:
            continue
        value = _any_value(pair.value)
        # Truncate rather than drop: a long value is usually still useful as a
        # discriminator, and silently losing the whole attribute is worse.
        out[key] = value[:MAX_ATTRIBUTE_LENGTH]
    return out, redacted


def _event_name(record) -> str:
    """Locate the event name across OTLP revisions.

    Newer SDKs put it in a dedicated LogRecord field; older ones use an
    `event.name` attribute; some fall back to Body. Checking all three costs
    nothing and removes a whole class of "why is the dashboard empty" bug.
    """
    name = getattr(record, "event_name", "")
    if name:
        return name
    for pair in record.attributes:
        if pair.key == "event.name":
            return _any_value(pair.value)
    if record.body.WhichOneof("value") == "string_value":
        return record.body.string_value
    return ""


def _hex_to_b64(value: str) -> str:
    return base64.b64encode(bytes.fromhex(value)).decode()


def _fix_json_trace_ids(payload: dict) -> dict:
    """Converts hex `traceId`/`spanId` to the base64 protobuf JSON expects.

    OTLP/JSON's own convention for these two fields is hex, but protobuf's
    generic JSON mapping (what `json_format.ParseDict` implements) expects
    bytes fields as base64. Every real exporter follows the OTLP convention,
    so parsing straight through `json_format` silently mis-decodes -- or
    outright rejects -- every log record's trace context. Converting the two
    fields before handing the dict to `json_format` is cheaper than a custom
    parser and touches nothing else in the message.
    """
    for resource_logs in payload.get("resourceLogs") or ():
        for scope_logs in resource_logs.get("scopeLogs") or ():
            for record in scope_logs.get("logRecords") or ():
                _hex_fields_to_b64(record, "traceId", "spanId")
    return payload


def _hex_fields_to_b64(record: dict, *keys: str) -> None:
    for key in keys:
        value = record.get(key)
        if isinstance(value, str) and value:
            try:
                record[key] = _hex_to_b64(value)
            except ValueError:
                # Not hex after all -- leave it for json_format to accept or
                # reject on its own terms.
                continue


def _fix_json_span_ids(payload: dict) -> dict:
    """Same conversion as `_fix_json_trace_ids`, for spans.

    A span carries a third id `_fix_json_trace_ids` never needed to touch --
    `parentSpanId` -- which is empty-string for a root span rather than
    absent, so the same "only convert a non-empty string" guard in
    `_hex_fields_to_b64` handles it without a special case.
    """
    for resource_spans in payload.get("resourceSpans") or ():
        for scope_spans in resource_spans.get("scopeSpans") or ():
            for span in scope_spans.get("spans") or ():
                _hex_fields_to_b64(span, "traceId", "spanId", "parentSpanId")
    return payload


def decode_logs(body: bytes, *, json_payload: bool, tenant_id: str) -> DecodedBatch:
    request = ExportLogsServiceRequest()
    if json_payload:
        payload = _fix_json_trace_ids(json.loads(body.decode("utf-8")))
        json_format.ParseDict(payload, request)
    else:
        request.ParseFromString(body)

    batch = DecodedBatch()

    for resource_logs in request.resource_logs:
        resource, resource_redacted = _attributes(
            resource_logs.resource.attributes, allowlist=ALLOWED_RESOURCE_ATTRIBUTES
        )
        batch.redacted += resource_redacted

        for scope_logs in resource_logs.scope_logs:
            dialect = dialects.select(scope_logs.scope.name, resource)

            for record in scope_logs.log_records:
                if dialect is not None:
                    name, attributes, ok = _decode_dialect_record(dialect, record, batch)
                    if not ok:
                        continue
                else:
                    name = _event_name(record)
                    if not any(name.startswith(prefix) for prefix in dialects.KNOWN_EVENT_PREFIXES):
                        # Not ours. A developer may point one collector at
                        # several backends; silently storing another
                        # product's telemetry would be both wrong and a
                        # compliance surprise.
                        batch.rejected += 1
                        continue

                    attributes, redacted = _attributes(record.attributes)
                    batch.redacted += redacted

                timestamp = record.time_unix_nano or record.observed_time_unix_nano
                if not timestamp:
                    batch.rejected += 1
                    continue

                batch.events.append(
                    {
                        "tenant_id": tenant_id,
                        "ts_nano": timestamp,
                        "event_name": name,
                        # Tenancy is set from the authenticated key by the caller and
                        # is never read from the payload -- see receiver docstring.
                        "resource": resource,
                        "attributes": attributes,
                        "trace_id": record.trace_id.hex(),
                        "span_id": record.span_id.hex(),
                        "severity": record.severity_text,
                    }
                )

    return batch


def _decode_dialect_record(dialect, record, batch: DecodedBatch) -> tuple[str, dict, bool]:
    """Runs one dialect over one record. Returns (name, attributes, keep)."""
    attributes, redacted = _attributes(record.attributes)
    batch.redacted += redacted

    body_kind = record.body.WhichOneof("value")
    if body_kind == "kvlist_value":
        body = kvlist_to_dict(record.body)
    elif body_kind == "string_value":
        body = record.body.string_value
    else:
        body = None

    canonical = dialect.normalise(record, attributes, body)
    if canonical is None:
        # Understood and deliberately not kept -- see DecodedBatch.ignored.
        batch.ignored += 1
        return "", {}, False
    return canonical.event_name, canonical.attributes, True


def decode_metrics(body: bytes, *, json_payload: bool, tenant_id: str) -> DecodedBatch:
    request = ExportMetricsServiceRequest()
    if json_payload:
        json_format.Parse(body.decode("utf-8"), request)
    else:
        request.ParseFromString(body)

    batch = DecodedBatch()

    for resource_metrics in request.resource_metrics:
        resource, resource_redacted = _attributes(
            resource_metrics.resource.attributes, allowlist=ALLOWED_RESOURCE_ATTRIBUTES
        )
        batch.redacted += resource_redacted

        for scope_metrics in resource_metrics.scope_metrics:
            for metric in scope_metrics.metrics:
                if not any(
                    metric.name.startswith(prefix) for prefix in dialects.KNOWN_EVENT_PREFIXES
                ):
                    batch.rejected += 1
                    continue

                # Claude Code emits counters only. Gauges and histograms are
                # counted as rejected rather than parsed, so if that ever
                # changes it shows up in the ingest dashboard instead of
                # vanishing.
                kind = metric.WhichOneof("data")
                if kind != "sum":
                    batch.rejected += 1
                    continue

                # Delta is the CLI's default temporality and the only one that
                # sums correctly across restarts. Cumulative points would need
                # per-series state we deliberately do not keep.
                is_delta = metric.sum.aggregation_temporality == 1

                for point in metric.sum.data_points:
                    attributes, redacted = _attributes(point.attributes)
                    batch.redacted += redacted

                    value = point.as_double if point.HasField("as_double") else float(point.as_int)
                    batch.metrics.append(
                        {
                            "tenant_id": tenant_id,
                            "ts_nano": point.time_unix_nano,
                            "metric_name": metric.name,
                            "value": value,
                            "is_delta": is_delta,
                            "resource": resource,
                            "attributes": attributes,
                        }
                    )

    return batch


def decode_traces(body: bytes, *, json_payload: bool, tenant_id: str) -> DecodedBatch:
    """Decodes OTLP trace spans through the same dialect seam `decode_logs`
    uses, for the one vendor whose billing signal lives on a span rather
    than a log record (see `otlp.dialects.goose`'s module docstring).

    There is no no-dialect acceptance path here the way `decode_logs` has
    one: a "flat attributes, known event-name prefix" span with no dialect
    at all is not a shape this receiver has ever seen, so an unmatched scope
    is counted and dropped rather than guessed at -- exactly the contract
    `otlp/views.py::traces`'s old accept-and-discard-everything behaviour
    already had for every span, just now scoped down to "every span with no
    matching dialect" instead of "every span".
    """
    request = ExportTraceServiceRequest()
    if json_payload:
        payload = _fix_json_span_ids(json.loads(body.decode("utf-8")))
        json_format.ParseDict(payload, request)
    else:
        request.ParseFromString(body)

    batch = DecodedBatch()

    for resource_spans in request.resource_spans:
        resource, resource_redacted = _attributes(
            resource_spans.resource.attributes, allowlist=ALLOWED_RESOURCE_ATTRIBUTES
        )
        batch.redacted += resource_redacted

        for scope_spans in resource_spans.scope_spans:
            dialect = dialects.select(scope_spans.scope.name, resource)
            if dialect is None:
                # Not a shape this receiver understands at all -- the same
                # "another product's telemetry" reasoning decode_logs's own
                # no-dialect branch applies to an unrecognised event prefix.
                batch.rejected += len(scope_spans.spans)
                continue

            for span in scope_spans.spans:
                attributes, redacted = _attributes(span.attributes)
                batch.redacted += redacted

                canonical = dialect.normalise(span, attributes, None)
                if canonical is None:
                    # Understood and deliberately not kept -- most spans on
                    # a Goose trace are turn/tool-call bookkeeping or would
                    # carry prompt content; see DecodedBatch.ignored.
                    batch.ignored += 1
                    continue

                timestamp = span.end_time_unix_nano or span.start_time_unix_nano
                if not timestamp:
                    batch.rejected += 1
                    continue

                batch.events.append(
                    {
                        "tenant_id": tenant_id,
                        "ts_nano": timestamp,
                        "event_name": canonical.event_name,
                        "resource": resource,
                        "attributes": canonical.attributes,
                        "trace_id": span.trace_id.hex(),
                        "span_id": span.span_id.hex(),
                        "severity": "",
                    }
                )

    return batch
