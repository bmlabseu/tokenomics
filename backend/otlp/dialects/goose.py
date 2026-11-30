"""Goose (github.com/block/goose): a trace-span dialect, not a log dialect.

Every other dialect in this package normalises a `LogRecord`. Goose is the
first (and, while `otlp/views.py::traces` decodes no other vendor's spans,
the only) dialect that normalises an OTLP trace **span** instead -- its
per-request usage genuinely has nowhere else to live. Confirmed by capturing
a real `goose run` export against a fake OTLP collector
(`backend/tests/agent_e2e/test_goose_container.py`), not read from source
alone: a `stream_response_from_provider` span
(`crates/goose/src/agents/reply_parts.rs`) carries OpenTelemetry GenAI
semantic-convention attributes --

    session.id                          "20260829_1"
    gen_ai.provider.name                "openai"
    gen_ai.request.model                "deepseek-v4-flash"
    gen_ai.usage.input_tokens           120
    gen_ai.usage.output_tokens          30
    gen_ai.usage.cache_read.input_tokens 20

-- on the resource `service.name=goose`, `service.namespace=goose`, scope
`goose`. `session.id` is a real span attribute, not a gap: Goose already
spells its session id the same way our own canonical join key does, so no
trace-id fallback is needed here (unlike a vendor with no session attribute
at all, which would need one and should say so).

`gen_ai.usage.cache_creation` has no observed attribute name -- DeepSeek
(this dialect's fake-LLM stand-in) reports no cache-write usage at all, and
no real Goose export with a cache-writing provider has been captured yet.
Left unset rather than guessed at; `token_counts` in `enrich.py` already
treats a missing token type as zero, which is the honest answer until one is
seen on the wire.

**Other Goose spans on the same trace carry prompt content and must never
reach a row**: `reply`/`reply_stream` set `user_message`/`trace_input`/
`trace_output` to the actual conversation text, and `dispatch_tool_call` sets
`input` to the full tool-call JSON (arguments included). This dialect never
builds an attributes dict from those spans at all -- `normalise` returns
`None` (ignored, not rejected) for every span name except
`stream_response_from_provider`, and even for that one span, only the
handful of GenAI attributes named above are ever read. Nothing is passed
through by iterating the span's own attribute list.
"""

from __future__ import annotations

from otlp.dialects.base import Canonical

RESOURCE_SERVICE_NAME = "goose"
SPAN_NAME = "stream_response_from_provider"


class GooseDialect:
    tool = "goose"

    def matches(self, scope_name: str, resource: dict[str, str]) -> bool:
        return resource.get("service.name") == RESOURCE_SERVICE_NAME or scope_name == "goose"

    def normalise(self, record, attributes: dict[str, str], body: object) -> Canonical | None:
        """`record` is a `Span` protobuf when `decode_traces` calls this --
        it calls dialects directly rather than through the LogRecord-shaped
        `_decode_dialect_record` helper `decode_logs` uses. Span timing
        (start/end nanos) lives on the span message itself, not in its
        attribute list, which is why this reads `record` directly for
        `duration_ms` rather than only consulting `attributes`.

        `matches` keys on the *resource*, which is shared by every signal a
        process exports -- so `decode_logs` will hand this dialect Goose's
        own **log** records too (`goose.session_starts` and friends, real
        counters with no model/provider `enrich.py` could price -- see its
        own module comment). A `LogRecord` has no `.name`/timing fields, so
        this is checked defensively rather than assumed away: anything that
        does not look like the one span type this dialect bills is ignored,
        not crashed on.
        """
        if not hasattr(record, "start_time_unix_nano") or record.name != SPAN_NAME:
            # Every other span on a Goose trace -- the turn-level `reply`,
            # the per-tool-call `dispatch_tool_call`, plugin hook spans --
            # carries no priceable usage of its own (the parent `reply`/
            # `reply_stream` spans do sum the same tokens, but summing them
            # again per turn would double the very number this exists to
            # get right) or carries prompt content outright. Ignored, not
            # rejected: Goose is a known, understood exporter: this is "we
            # do not bill this span type", not "we do not recognise this
            # export".
            return None

        model = attributes.get("gen_ai.request.model") or attributes.get("gen_ai.response.model")
        if not model:
            # No model means nothing to price and nothing `enrich_event`
            # could key a rate lookup on; not worth a row.
            return None

        session_id = attributes.get("session.id") or record.trace_id.hex()

        kept = {
            "session.id": session_id,
            "model": model,
            "provider": attributes.get("gen_ai.provider.name", ""),
            "input_tokens": attributes.get("gen_ai.usage.input_tokens", "0"),
            "output_tokens": attributes.get("gen_ai.usage.output_tokens", "0"),
            "cache_read_tokens": attributes.get("gen_ai.usage.cache_read.input_tokens", "0"),
            "request_id": record.span_id.hex(),
            "duration_ms": str(
                max(0, record.end_time_unix_nano - record.start_time_unix_nano) // 1_000_000
            ),
        }
        return Canonical("goose.api_request", kept)
