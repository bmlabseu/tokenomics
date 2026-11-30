"""The dialect seam that lets non-Claude-Code OTLP exports reach the facts.

decode.py used to reject anything whose event name did not start with
`claude_code.`, dropping every other agent's export at the HTTP boundary even
though `enrich.TOOL_BY_EVENT_PREFIX` and the ClickHouse fact view have
understood other tools for a while. These pin the two paths that now work:

  * a dialect (dsh's structured-body logs, Reasonix's own sidecar output) is
    normalised to our shape before the rest of the decoder ever sees it, and
    can never leak a body -- prompts, tool arguments, file contents -- onto a
    row;
  * a tool that already speaks our shape (no dialect involved) is accepted or
    rejected purely on its event name prefix, against the one registry
    `enrich.py` and the acceptance check both read.
"""

from __future__ import annotations

import json

import pytest
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.common.v1.common_pb2 import (
    AnyValue,
    ArrayValue,
    InstrumentationScope,
    KeyValue,
    KeyValueList,
)
from opentelemetry.proto.logs.v1.logs_pb2 import LogRecord, ResourceLogs, ScopeLogs
from opentelemetry.proto.resource.v1.resource_pb2 import Resource
from opentelemetry.proto.trace.v1.trace_pb2 import ResourceSpans, ScopeSpans, Span

from otlp import decode
from otlp.dialects import kvlist_to_dict

T0 = 1_786_000_000_000_000_000


def _av(value) -> AnyValue:
    """Builds an AnyValue from a plain Python value, recursively."""
    if isinstance(value, bool):
        return AnyValue(bool_value=value)
    if isinstance(value, int):
        return AnyValue(int_value=value)
    if isinstance(value, str):
        return AnyValue(string_value=value)
    if isinstance(value, dict):
        return AnyValue(
            kvlist_value=KeyValueList(
                values=[KeyValue(key=k, value=_av(v)) for k, v in value.items()]
            )
        )
    if isinstance(value, list):
        return AnyValue(array_value=ArrayValue(values=[_av(v) for v in value]))
    raise TypeError(f"unsupported test fixture value: {value!r}")


def _attrs(**kv) -> list[KeyValue]:
    return [KeyValue(key=k, value=_av(v)) for k, v in kv.items()]


def _export(*, resource: dict | None = None, scope_name: str = "", records: list[LogRecord]):
    return ExportLogsServiceRequest(
        resource_logs=[
            ResourceLogs(
                resource=Resource(attributes=_attrs(**(resource or {}))),
                scope_logs=[
                    ScopeLogs(
                        scope=InstrumentationScope(name=scope_name),
                        log_records=records,
                    )
                ],
            )
        ]
    )


def _decode(request: ExportLogsServiceRequest) -> decode.DecodedBatch:
    return decode.decode_logs(request.SerializeToString(), json_payload=False, tenant_id="t1")


def _span_export(*, resource: dict | None = None, scope_name: str = "", spans: list[Span]):
    return ExportTraceServiceRequest(
        resource_spans=[
            ResourceSpans(
                resource=Resource(attributes=_attrs(**(resource or {}))),
                scope_spans=[ScopeSpans(scope=InstrumentationScope(name=scope_name), spans=spans)],
            )
        ]
    )


def _decode_traces(request: ExportTraceServiceRequest) -> decode.DecodedBatch:
    return decode.decode_traces(request.SerializeToString(), json_payload=False, tenant_id="t1")


# ---------------------------------------------------------------------------
# dsh
# ---------------------------------------------------------------------------


def test_dsh_assistant_message_becomes_an_api_request_without_the_prompt():
    body = {
        "turn": 3,
        "step": 1,
        "message": {
            "id": "m1",
            "role": "assistant",
            "content": [{"type": "text", "text": "SECRET_PROMPT_TEXT"}],
            "source": {
                "kind": "model",
                "provider": "deepseek-official",
                "model": "deepseek-v4-flash",
            },
        },
        "usage": {
            "inputTokens": 1000,
            "outputTokens": 500,
            "cacheReadTokens": 200,
            "cacheWriteTokens": 50,
            "reasoningTokens": 75,
        },
    }
    record = LogRecord(
        time_unix_nano=T0,
        attributes=_attrs(
            **{"session.id": "sess-1", "event.type": "assistant/message", "event.seq": 7}
        ),
        body=_av(body),
    )
    request = _export(resource={"service.name": "deepseek-harness"}, records=[record])

    batch = _decode(request)

    assert batch.rejected == 0
    assert batch.ignored == 0
    assert len(batch.events) == 1
    event = batch.events[0]
    assert event["event_name"] == "dsh.api_request"
    assert event["attributes"]["model"] == "deepseek-v4-flash"
    assert event["attributes"]["provider"] == "deepseek-official"
    assert event["attributes"]["input_tokens"] == "1000"
    assert event["attributes"]["output_tokens"] == "500"
    assert event["attributes"]["cache_read_tokens"] == "200"
    assert event["attributes"]["cache_creation_tokens"] == "50"
    assert event["attributes"]["reasoning_tokens"] == "75"
    assert event["attributes"]["reasoning_billed_in_output"] == "true"
    assert event["attributes"]["request_id"] == "sess-1:7"
    assert "SECRET_PROMPT_TEXT" not in json.dumps(batch.events)


def test_dsh_assistant_message_without_usage_is_ignored():
    body = {
        "turn": 1,
        "step": 1,
        "message": {
            "id": "m1",
            "role": "assistant",
            "content": [{"type": "text", "text": "no usage on this one"}],
            "source": {
                "kind": "model",
                "provider": "deepseek-official",
                "model": "deepseek-v4-flash",
            },
        },
    }
    record = LogRecord(
        time_unix_nano=T0,
        attributes=_attrs(
            **{"session.id": "sess-1", "event.type": "assistant/message", "event.seq": 1}
        ),
        body=_av(body),
    )
    request = _export(resource={"service.name": "deepseek-harness"}, records=[record])

    batch = _decode(request)

    assert batch.events == []
    assert batch.ignored == 1
    assert batch.rejected == 0


def test_dsh_tool_call_keeps_only_the_tool_name():
    body = {
        "turn": 1,
        "step": 2,
        "callId": "call-1",
        "name": "write_file",
        "arguments": {"path": "app.py", "content": "SECRET_FILE_CONTENT"},
    }
    record = LogRecord(
        time_unix_nano=T0,
        attributes=_attrs(**{"session.id": "sess-1", "event.type": "tool/call", "event.seq": 2}),
        body=_av(body),
    )
    request = _export(resource={"service.name": "deepseek-harness"}, records=[record])

    batch = _decode(request)

    assert len(batch.events) == 1
    event = batch.events[0]
    assert event["event_name"] == "dsh.tool_call"
    assert event["attributes"]["tool_name"] == "write_file"
    assert event["attributes"]["call_id"] == "call-1"
    assert "arguments" not in event["attributes"]
    assert "path" not in event["attributes"]
    assert "SECRET_FILE_CONTENT" not in json.dumps(batch.events)


def test_dsh_tool_result_records_success_not_the_payload():
    body = {"turn": 1, "step": 2, "message": {"role": "tool", "content": "irrelevant"}}
    record = LogRecord(
        time_unix_nano=T0,
        attributes=_attrs(**{"session.id": "sess-1", "event.type": "tool/result", "event.seq": 3}),
        body=_av(body),
    )
    request = _export(resource={"service.name": "deepseek-harness"}, records=[record])

    batch = _decode(request)

    assert len(batch.events) == 1
    assert batch.events[0]["event_name"] == "dsh.tool_result"
    assert batch.events[0]["attributes"]["success"] == "true"


def test_dsh_tool_result_carries_the_call_id():
    body = {"turn": 1, "step": 2, "callId": "call-1", "message": {"role": "tool"}}
    record = LogRecord(
        time_unix_nano=T0,
        attributes=_attrs(**{"session.id": "sess-1", "event.type": "tool/result", "event.seq": 3}),
        body=_av(body),
    )
    request = _export(resource={"service.name": "deepseek-harness"}, records=[record])

    batch = _decode(request)

    assert batch.events[0]["attributes"]["call_id"] == "call-1"


@pytest.mark.parametrize(
    "event_type,event_name",
    [("turn/start", "dsh.turn_start"), ("turn/end", "dsh.turn_end")],
)
def test_dsh_turn_boundaries_carry_only_turn(event_type, event_name):
    body = {"turn": 3, "reason": {"kind": "success"}}
    record = LogRecord(
        time_unix_nano=T0,
        attributes=_attrs(**{"session.id": "sess-1", "event.type": event_type, "event.seq": 1}),
        body=_av(body),
    )
    request = _export(resource={"service.name": "deepseek-harness"}, records=[record])

    batch = _decode(request)

    assert len(batch.events) == 1
    event = batch.events[0]
    assert event["event_name"] == event_name
    assert event["attributes"] == {"session.id": "sess-1", "turn": "3"}


@pytest.mark.parametrize(
    "event_type,event_name",
    [("step/start", "dsh.step_start"), ("step/end", "dsh.step_end")],
)
def test_dsh_step_boundaries_carry_turn_and_step(event_type, event_name):
    body = {"turn": 3, "step": 1}
    record = LogRecord(
        time_unix_nano=T0,
        attributes=_attrs(**{"session.id": "sess-1", "event.type": event_type, "event.seq": 1}),
        body=_av(body),
    )
    request = _export(resource={"service.name": "deepseek-harness"}, records=[record])

    batch = _decode(request)

    assert len(batch.events) == 1
    event = batch.events[0]
    assert event["event_name"] == event_name
    assert event["attributes"] == {"session.id": "sess-1", "turn": "3", "step": "1"}


def test_dsh_assistant_chunk_becomes_first_token_only_when_flagged():
    body = {"turn": 2, "step": 1, "firstToken": True}
    record = LogRecord(
        time_unix_nano=T0,
        attributes=_attrs(
            **{"session.id": "sess-1", "event.type": "assistant/chunk", "event.seq": 1}
        ),
        body=_av(body),
    )
    request = _export(resource={"service.name": "deepseek-harness"}, records=[record])

    batch = _decode(request)

    assert len(batch.events) == 1
    event = batch.events[0]
    assert event["event_name"] == "dsh.first_token"
    assert event["attributes"] == {"session.id": "sess-1", "turn": "2", "step": "1"}


def test_dsh_assistant_chunk_without_the_flag_is_ignored():
    body = {"turn": 2, "step": 1}
    record = LogRecord(
        time_unix_nano=T0,
        attributes=_attrs(
            **{"session.id": "sess-1", "event.type": "assistant/chunk", "event.seq": 1}
        ),
        body=_av(body),
    )
    request = _export(resource={"service.name": "deepseek-harness"}, records=[record])

    batch = _decode(request)

    assert batch.events == []
    assert batch.ignored == 1
    assert batch.rejected == 0


def test_dsh_request_context_carries_the_routed_model():
    body = {"provider": "deepseek-official", "model": "deepseek-v4-flash", "contextWindow": 131072}
    record = LogRecord(
        time_unix_nano=T0,
        attributes=_attrs(
            **{"session.id": "sess-1", "event.type": "request/context", "event.seq": 1}
        ),
        body=_av(body),
    )
    request = _export(resource={"service.name": "deepseek-harness"}, records=[record])

    batch = _decode(request)

    assert len(batch.events) == 1
    event = batch.events[0]
    assert event["event_name"] == "dsh.request_context"
    assert event["attributes"] == {
        "session.id": "sess-1",
        "provider": "deepseek-official",
        "model": "deepseek-v4-flash",
        "context_window": "131072",
    }


def test_dsh_request_context_without_a_context_window_is_still_emitted():
    body = {"provider": "deepseek-official", "model": "deepseek-v4-flash"}
    record = LogRecord(
        time_unix_nano=T0,
        attributes=_attrs(
            **{"session.id": "sess-1", "event.type": "request/context", "event.seq": 1}
        ),
        body=_av(body),
    )
    request = _export(resource={"service.name": "deepseek-harness"}, records=[record])

    batch = _decode(request)

    assert len(batch.events) == 1
    assert batch.events[0]["attributes"]["context_window"] == ""


def test_dsh_tool_result_with_error_is_not_a_success():
    body = {"turn": 1, "step": 2, "message": {}, "error": {"message": "boom"}}
    record = LogRecord(
        time_unix_nano=T0,
        attributes=_attrs(**{"session.id": "sess-1", "event.type": "tool/result", "event.seq": 4}),
        body=_av(body),
    )
    request = _export(resource={"service.name": "deepseek-harness"}, records=[record])

    batch = _decode(request)

    assert batch.events[0]["attributes"]["success"] == "false"


def test_dsh_user_message_is_ignored_not_rejected():
    record = LogRecord(
        time_unix_nano=T0,
        attributes=_attrs(**{"session.id": "sess-1", "event.type": "user/message", "event.seq": 0}),
        body=_av({"content": "hello"}),
    )
    request = _export(resource={"service.name": "deepseek-harness"}, records=[record])

    batch = _decode(request)

    assert batch.events == []
    assert batch.ignored == 1
    assert batch.rejected == 0


def test_dsh_matches_by_scope_name_too():
    record = LogRecord(
        time_unix_nano=T0,
        attributes=_attrs(**{"session.id": "sess-1", "event.type": "user/message", "event.seq": 0}),
        body=_av({"content": "hello"}),
    )
    request = _export(
        scope_name="@deepseek-ai/dsh-session-telemetry-otel-node",
        records=[record],
    )

    batch = _decode(request)

    # Recognised as dsh (ignored, not rejected) purely from the scope name,
    # with no matching resource attribute at all.
    assert batch.ignored == 1
    assert batch.rejected == 0


# ---------------------------------------------------------------------------
# claude_code
#
# A real Claude Code session (backend/tests/containers/claude_code/) sets
# `event.name` to the bare event and puts the vendor identification only in
# the scope name -- see otlp/dialects/claude_code.py's module docstring for
# how that was found and why the no-dialect acceptance check alone could
# never have caught it.
# ---------------------------------------------------------------------------


def test_claude_code_bare_event_name_gets_the_claude_code_prefix():
    record = LogRecord(
        time_unix_nano=T0,
        attributes=_attrs(
            **{
                "event.name": "api_request",
                "session.id": "sess-1",
                "model": "claude-opus-5",
                "input_tokens": "120",
                "output_tokens": "30",
                "cache_read_tokens": "15",
                "cache_creation_tokens": "40",
            }
        ),
    )
    request = _export(scope_name="com.anthropic.claude_code.events", records=[record])

    batch = _decode(request)

    assert len(batch.events) == 1
    assert batch.events[0]["event_name"] == "claude_code.api_request"
    assert batch.events[0]["attributes"]["model"] == "claude-opus-5"
    assert batch.events[0]["attributes"]["input_tokens"] == "120"


def test_claude_code_strips_prompt_and_response_attributes():
    record = LogRecord(
        time_unix_nano=T0,
        attributes=_attrs(
            **{
                "event.name": "assistant_response",
                "session.id": "sess-1",
                "response": "SECRET_RESPONSE_TEXT",
                "response_length": "42",
            }
        ),
    )
    request = _export(scope_name="com.anthropic.claude_code.events", records=[record])

    batch = _decode(request)

    assert len(batch.events) == 1
    assert "response" not in batch.events[0]["attributes"]
    assert batch.events[0]["attributes"]["response_length"] == "42"
    assert "SECRET_RESPONSE_TEXT" not in json.dumps(batch.events)


def test_claude_code_matches_only_its_own_scope():
    """The same bare `api_request` name outside Claude Code's scope must not
    be claimed by this dialect -- it falls through to the no-dialect
    acceptance check instead, and is rejected there for lacking a known
    prefix, same as before this dialect existed.
    """
    record = LogRecord(time_unix_nano=T0, attributes=_attrs(**{"event.name": "api_request"}))
    request = _export(scope_name="some-other-vendor.events", records=[record])

    batch = _decode(request)

    assert batch.events == []
    assert batch.rejected == 1


# ---------------------------------------------------------------------------
# reasonix
# ---------------------------------------------------------------------------


def test_reasonix_canonical_record_is_accepted():
    record = LogRecord(
        time_unix_nano=T0,
        event_name="reasonix.api_request",
        attributes=_attrs(
            **{
                "session.id": "sess-1",
                "model": "deepseek-v4-flash",
                "provider": "deepseek",
                "input_tokens": "10",
                "output_tokens": "5",
            }
        ),
    )
    request = _export(resource={"service.name": "reasonix-tokenomics"}, records=[record])

    batch = _decode(request)

    assert len(batch.events) == 1
    assert batch.events[0]["event_name"] == "reasonix.api_request"
    assert batch.events[0]["attributes"]["model"] == "deepseek-v4-flash"


def test_reasonix_strips_attributes_outside_the_allowlist():
    record = LogRecord(
        time_unix_nano=T0,
        event_name="reasonix.api_request",
        attributes=_attrs(
            **{
                "session.id": "sess-1",
                "model": "deepseek-v4-flash",
                "prompt": "SECRET_PROMPT_TEXT",
            }
        ),
    )
    request = _export(resource={"service.name": "reasonix-tokenomics"}, records=[record])

    batch = _decode(request)

    assert len(batch.events) == 1
    assert "prompt" not in batch.events[0]["attributes"]
    assert "SECRET_PROMPT_TEXT" not in json.dumps(batch.events)


def test_reasonix_non_reasonix_event_name_is_ignored():
    record = LogRecord(
        time_unix_nano=T0,
        event_name="internal.debug",
        attributes=_attrs(**{"session.id": "sess-1"}),
    )
    request = _export(resource={"service.name": "reasonix-tokenomics"}, records=[record])

    batch = _decode(request)

    assert batch.events == []
    assert batch.ignored == 1
    assert batch.rejected == 0


# ---------------------------------------------------------------------------
# kimi_cli
# ---------------------------------------------------------------------------


def test_kimi_cli_canonical_record_is_accepted():
    record = LogRecord(
        time_unix_nano=T0,
        event_name="kimi_cli.api_request",
        attributes=_attrs(
            **{
                "session.id": "sess-1",
                "model": "kimi-for-coding",
                "provider": "moonshot",
                "input_tokens": "10",
                "output_tokens": "5",
            }
        ),
    )
    request = _export(resource={"service.name": "kimi-cli-tokenomics"}, records=[record])

    batch = _decode(request)

    assert len(batch.events) == 1
    assert batch.events[0]["event_name"] == "kimi_cli.api_request"
    assert batch.events[0]["attributes"]["model"] == "kimi-for-coding"


def test_kimi_cli_strips_attributes_outside_the_allowlist():
    record = LogRecord(
        time_unix_nano=T0,
        event_name="kimi_cli.api_request",
        attributes=_attrs(
            **{
                "session.id": "sess-1",
                "model": "kimi-for-coding",
                "prompt": "SECRET_PROMPT_TEXT",
            }
        ),
    )
    request = _export(resource={"service.name": "kimi-cli-tokenomics"}, records=[record])

    batch = _decode(request)

    assert len(batch.events) == 1
    assert "prompt" not in batch.events[0]["attributes"]
    assert "SECRET_PROMPT_TEXT" not in json.dumps(batch.events)


def test_kimi_cli_non_kimi_cli_event_name_is_ignored():
    record = LogRecord(
        time_unix_nano=T0,
        event_name="internal.debug",
        attributes=_attrs(**{"session.id": "sess-1"}),
    )
    request = _export(resource={"service.name": "kimi-cli-tokenomics"}, records=[record])

    batch = _decode(request)

    assert batch.events == []
    assert batch.ignored == 1
    assert batch.rejected == 0


def test_kimi_cli_matches_by_scope_name_too():
    """`agent_configs`'s own hook wiring never sets a resource, only the
    sidecar's scope name -- confirmed by reading tokenomics-kimi-cli-sidecar.py's
    `_build_export`, which sets both, but this pins the fallback in case a
    future refactor of the sidecar keeps one and drops the other.
    """
    record = LogRecord(
        time_unix_nano=T0,
        event_name="kimi_cli.api_request",
        attributes=_attrs(**{"session.id": "sess-1", "model": "kimi-for-coding"}),
    )
    request = _export(scope_name="tokenomics.kimi-cli-sidecar", records=[record])

    batch = _decode(request)

    assert len(batch.events) == 1


# ---------------------------------------------------------------------------
# goose (trace spans, not log records -- see otlp.dialects.goose)
# ---------------------------------------------------------------------------


def _goose_span(name: str, **attrs) -> Span:
    return Span(
        name=name,
        trace_id=bytes.fromhex("11" * 16),
        span_id=bytes.fromhex("22" * 8),
        start_time_unix_nano=T0,
        end_time_unix_nano=T0 + 250_000_000,  # +250ms
        attributes=_attrs(**attrs),
    )


def test_goose_stream_response_span_becomes_a_priced_api_request():
    span = _goose_span(
        "stream_response_from_provider",
        **{
            "session.id": "20260829_1",
            "gen_ai.provider.name": "openai",
            "gen_ai.request.model": "deepseek-v4-flash",
            "gen_ai.usage.input_tokens": 120,
            "gen_ai.usage.output_tokens": 30,
            "gen_ai.usage.cache_read.input_tokens": 20,
        },
    )
    request = _span_export(resource={"service.name": "goose"}, spans=[span])

    batch = _decode_traces(request)

    assert batch.rejected == 0
    assert batch.ignored == 0
    assert len(batch.events) == 1
    event = batch.events[0]
    assert event["event_name"] == "goose.api_request"
    assert event["attributes"]["session.id"] == "20260829_1"
    assert event["attributes"]["model"] == "deepseek-v4-flash"
    assert event["attributes"]["provider"] == "openai"
    assert event["attributes"]["input_tokens"] == "120"
    assert event["attributes"]["output_tokens"] == "30"
    assert event["attributes"]["cache_read_tokens"] == "20"
    assert event["attributes"]["duration_ms"] == "250"
    assert event["attributes"]["request_id"] == "22" * 8
    assert event["trace_id"] == "11" * 16
    assert event["span_id"] == "22" * 8


def test_goose_non_billing_spans_on_the_same_trace_are_ignored_not_rejected():
    """`reply`, `reply_stream`, `dispatch_tool_call` and the plugin hook spans
    all share Goose's resource/scope but carry no priceable usage of their
    own (or, worse, the actual prompt/tool-call content) -- see
    `GooseDialect.normalise`'s docstring. None of them may become a row.
    """
    reply = _goose_span(
        "reply", **{"session.id": "20260829_1", "user_message": "SECRET_PROMPT_TEXT"}
    )
    tool_call = _goose_span(
        "dispatch_tool_call",
        **{
            "session.id": "20260829_1",
            "gen_ai.tool.name": "developer__write",
            "input": '{"tool":"developer__write","arguments":{"content":"SECRET_PROMPT_TEXT"}}',
        },
    )
    hook = _goose_span(
        "execute_hook", **{"session.id": "20260829_1", "goose.hook.event": "SessionEnd"}
    )
    request = _span_export(resource={"service.name": "goose"}, spans=[reply, tool_call, hook])

    batch = _decode_traces(request)

    assert batch.events == []
    assert batch.rejected == 0
    assert batch.ignored == 3
    assert "SECRET_PROMPT_TEXT" not in json.dumps(
        [{"attributes": e["attributes"]} for e in batch.events]
    )


def test_goose_stream_response_span_with_no_model_is_dropped_not_priced():
    span = _goose_span(
        "stream_response_from_provider",
        **{"session.id": "20260829_1", "gen_ai.usage.input_tokens": 10},
    )
    request = _span_export(resource={"service.name": "goose"}, spans=[span])

    batch = _decode_traces(request)

    assert batch.events == []
    assert batch.ignored == 1
    assert batch.rejected == 0


def test_goose_matches_by_scope_name_too():
    span = _goose_span(
        "stream_response_from_provider",
        **{
            "session.id": "20260829_1",
            "gen_ai.provider.name": "anthropic",
            "gen_ai.request.model": "claude-x",
            "gen_ai.usage.input_tokens": 1,
            "gen_ai.usage.output_tokens": 1,
        },
    )
    request = _span_export(scope_name="goose", spans=[span])

    batch = _decode_traces(request)

    assert len(batch.events) == 1


def test_a_span_from_an_exporter_with_no_matching_dialect_is_rejected_not_ignored():
    """The trace equivalent of an unrecognised log event-name prefix: not a
    shape this receiver understands at all, which is `rejected` (feeds the
    OTLP partial-success count) rather than `ignored` (a recognised vendor,
    an event type we choose not to bill).
    """
    span = _goose_span("stream_response_from_provider", **{"gen_ai.usage.input_tokens": 1})
    request = _span_export(resource={"service.name": "some-other-cli"}, spans=[span])

    batch = _decode_traces(request)

    assert batch.events == []
    assert batch.ignored == 0
    assert batch.rejected == 1


def test_goose_log_records_on_the_same_resource_are_ignored_not_crashed_on():
    """`GooseDialect.matches` keys on the resource, which every signal a
    process exports shares -- so `decode_logs` hands this dialect Goose's
    own log records too (session-wide counters, no model/provider). A
    `LogRecord` has none of the span fields `normalise` reads for a real
    span; this pins that it degrades to "ignored" rather than raising.
    """
    record = LogRecord(
        time_unix_nano=T0,
        event_name="event goose-cli/src/cli.rs:2311",
        attributes=_attrs(**{"session.id": "20260829_1"}),
    )
    request = _export(resource={"service.name": "goose"}, scope_name="goose", records=[record])

    batch = _decode(request)

    assert batch.events == []
    assert batch.ignored == 1
    assert batch.rejected == 0


# ---------------------------------------------------------------------------
# cursor / copilot (agent/readers/local_usage.py) -- the reader speaks our
# canonical shape directly (like kimi_cli's sidecar), so these dialects are
# pass-through allowlists, not translators.
# ---------------------------------------------------------------------------


def test_cursor_canonical_record_is_accepted():
    record = LogRecord(
        time_unix_nano=T0,
        event_name="cursor.api_request",
        attributes=_attrs(
            **{
                "session.id": "composer-1",
                "model": "claude-4.5-sonnet-thinking",
                "provider": "anthropic",
                "input_tokens": "100",
                "output_tokens": "40",
                "request_id": "cursor:bubble:bubbleId:composer-1:uuid-1",
            }
        ),
    )
    request = _export(scope_name="tokenomics.reader.cursor", records=[record])

    batch = _decode(request)

    assert len(batch.events) == 1
    assert batch.events[0]["event_name"] == "cursor.api_request"
    assert batch.events[0]["attributes"]["model"] == "claude-4.5-sonnet-thinking"
    assert batch.events[0]["attributes"]["input_tokens"] == "100"


def test_cursor_strips_attributes_outside_the_allowlist():
    record = LogRecord(
        time_unix_nano=T0,
        event_name="cursor.api_request",
        attributes=_attrs(
            **{
                "session.id": "composer-1",
                "model": "claude-4.5-sonnet-thinking",
                "bubble_text": "SECRET_CHAT_TEXT",
            }
        ),
    )
    request = _export(scope_name="tokenomics.reader.cursor", records=[record])

    batch = _decode(request)

    assert len(batch.events) == 1
    assert "bubble_text" not in batch.events[0]["attributes"]
    assert "SECRET_CHAT_TEXT" not in json.dumps(batch.events)


def test_cursor_keeps_the_estimate_and_ts_source_flags():
    record = LogRecord(
        time_unix_nano=T0,
        event_name="cursor.api_request",
        attributes=_attrs(
            **{
                "session.id": "composer-1",
                "output_tokens": "12",
                "tokenomics.tokens_estimated": "true",
                "tokenomics.ts_source": "file_mtime",
            }
        ),
    )
    request = _export(scope_name="tokenomics.reader.cursor", records=[record])

    batch = _decode(request)

    assert batch.events[0]["attributes"]["tokenomics.tokens_estimated"] == "true"
    assert batch.events[0]["attributes"]["tokenomics.ts_source"] == "file_mtime"


def test_cursor_non_cursor_event_name_is_ignored():
    record = LogRecord(
        time_unix_nano=T0,
        event_name="internal.debug",
        attributes=_attrs(**{"session.id": "composer-1"}),
    )
    request = _export(scope_name="tokenomics.reader.cursor", records=[record])

    batch = _decode(request)

    assert batch.events == []
    assert batch.ignored == 1
    assert batch.rejected == 0


def test_cursor_matches_by_resource_service_name_too():
    record = LogRecord(
        time_unix_nano=T0,
        event_name="cursor.api_request",
        attributes=_attrs(**{"session.id": "composer-1", "output_tokens": "1"}),
    )
    request = _export(
        resource={"service.name": "tokenomics-local-reader-cursor"},
        scope_name="unrecognised-scope",
        records=[record],
    )

    batch = _decode(request)

    assert len(batch.events) == 1


def test_copilot_canonical_record_is_accepted():
    record = LogRecord(
        time_unix_nano=T0,
        event_name="copilot_chat.api_request",
        attributes=_attrs(
            **{
                "session.id": "sess-1",
                "model": "gpt-5.2",
                "provider": "openai",
                "input_tokens": "50",
                "output_tokens": "10",
                "cache_read_tokens": "5",
                "cache_creation_tokens": "2",
                "request_id": "copilot-store:sess-1:42:abcd1234",
            }
        ),
    )
    request = _export(scope_name="tokenomics.reader.copilot", records=[record])

    batch = _decode(request)

    assert len(batch.events) == 1
    assert batch.events[0]["event_name"] == "copilot_chat.api_request"
    assert batch.events[0]["attributes"]["cache_read_tokens"] == "5"


def test_copilot_strips_attributes_outside_the_allowlist():
    record = LogRecord(
        time_unix_nano=T0,
        event_name="copilot_chat.api_request",
        attributes=_attrs(
            **{
                "session.id": "sess-1",
                "reply_text": "SECRET_REPLY_TEXT",
            }
        ),
    )
    request = _export(scope_name="tokenomics.reader.copilot", records=[record])

    batch = _decode(request)

    assert len(batch.events) == 1
    assert "reply_text" not in batch.events[0]["attributes"]
    assert "SECRET_REPLY_TEXT" not in json.dumps(batch.events)


def test_copilot_non_copilot_event_name_is_ignored():
    record = LogRecord(
        time_unix_nano=T0,
        event_name="internal.debug",
        attributes=_attrs(**{"session.id": "sess-1"}),
    )
    request = _export(scope_name="tokenomics.reader.copilot", records=[record])

    batch = _decode(request)

    assert batch.events == []
    assert batch.ignored == 1
    assert batch.rejected == 0


def test_copilot_matches_by_resource_service_name_too():
    record = LogRecord(
        time_unix_nano=T0,
        event_name="copilot_chat.api_request",
        attributes=_attrs(**{"session.id": "sess-1", "output_tokens": "1"}),
    )
    request = _export(
        resource={"service.name": "tokenomics-local-reader-copilot"},
        scope_name="unrecognised-scope",
        records=[record],
    )

    batch = _decode(request)

    assert len(batch.events) == 1


# ---------------------------------------------------------------------------
# no-dialect acceptance matrix
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name,accepted",
    [
        ("codex.api_request", True),
        ("dsh.api_request", True),
        ("reasonix.api_request", True),
        ("kimi_cli.api_request", True),
        ("gen_ai.client.token.usage", False),
        ("acme.api_request", False),
    ],
)
def test_event_name_prefix_acceptance_without_a_dialect(name, accepted):
    """A tool already speaking our shape needs no dialect at all.

    dsh, reasonix and kimi_cli names are accepted here too when nothing about
    the scope/resource matched their dialect -- e.g. a future exporter that
    speaks the canonical shape directly. Acceptance is about the name, once
    no dialect claimed the record.
    """
    record = LogRecord(time_unix_nano=T0, event_name=name)
    request = _export(scope_name="unmatched-scope", records=[record])

    batch = _decode(request)

    if accepted:
        assert batch.rejected == 0
        assert len(batch.events) == 1
        assert batch.events[0]["event_name"] == name
    else:
        assert batch.rejected == 1
        assert batch.events == []


# ---------------------------------------------------------------------------
# codex
#
# Two real bugs found by running the pinned CLI against a fake endpoint
# (backend/tests/agent_e2e/test_codex_container.py), both closed by
# otlp/dialects/codex.py rather than decode.py -- see that module's
# docstring:
#
#   * Codex's own `codex_otel` tracing bridge sets the OTLP LogRecord's
#     dedicated `event_name` field to a Rust call site, not a semantic name;
#     `decode.py`'s `_event_name()` checks that field first and never reaches
#     the real name in the `event.name` attribute, so every record was
#     rejected.
#   * `codex.tool_result` carries the full shell command and its stdout in
#     `arguments`/`output`, regardless of `log_user_prompt` -- an allowlist
#     dialect makes omitting them the default rather than something to
#     remember.
# ---------------------------------------------------------------------------


def test_codex_event_name_field_is_ignored_in_favor_of_the_attribute():
    """The dedicated `event_name` field holds a Rust source location on real
    Codex output (`"event otel/src/events/session_telemetry.rs:570"`), not an
    event name -- the dialect must read `event.name` off the attribute
    instead of trusting the field the way `decode._event_name` does for
    every other vendor.
    """
    record = LogRecord(
        time_unix_nano=T0,
        event_name="event otel/src/events/session_telemetry.rs:570",
        attributes=_attrs(**{"event.name": "codex.conversation_starts", "model": "gpt-5-codex"}),
    )
    request = _export(scope_name="codex_otel.log_only", records=[record])

    batch = _decode(request)

    assert len(batch.events) == 1
    assert batch.events[0]["event_name"] == "codex.conversation_starts"
    assert batch.events[0]["attributes"]["model"] == "gpt-5-codex"


def test_codex_strips_arguments_and_output():
    record = LogRecord(
        time_unix_nano=T0,
        attributes=_attrs(
            **{
                "event.name": "codex.tool_result",
                "tool_name": "exec_command",
                "arguments": '{"cmd": "printf AGENT >> notes.txt", "workdir": "/work"}',
                "output": "Output:\nAGENT",
            }
        ),
    )
    request = _export(scope_name="codex_otel.log_only", records=[record])

    batch = _decode(request)

    assert len(batch.events) == 1
    attrs = batch.events[0]["attributes"]
    assert attrs["tool_name"] == "exec_command"
    assert "arguments" not in attrs
    assert "output" not in attrs
    assert "AGENT" not in json.dumps(batch.events)


def test_codex_sse_event_response_completed_becomes_a_priced_api_request():
    """Token counts are billed on codex.sse_event/response.completed, spelled
    `*_token_count` -- renamed onto the canonical `enrich.TOKEN_ATTRIBUTES`
    names every tool's fact row is read from, and re-emitted as
    `codex.api_request` since that is the name `WHERE endsWith(event_name,
    '.api_request')` (0025_fact_api_request_replacing.sql) selects on.
    """
    record = LogRecord(
        time_unix_nano=T0,
        attributes=_attrs(
            **{
                "event.name": "codex.sse_event",
                "event.kind": "response.completed",
                "model": "gpt-5-codex",
                "input_token_count": "500",
                "output_token_count": "40",
                "cached_token_count": "50",
                "reasoning_token_count": "12",
            }
        ),
    )
    request = _export(scope_name="codex_otel.log_only", records=[record])

    batch = _decode(request)

    assert len(batch.events) == 1
    event = batch.events[0]
    assert event["event_name"] == "codex.api_request"
    assert event["attributes"]["input_tokens"] == "500"
    assert event["attributes"]["output_tokens"] == "40"
    assert event["attributes"]["cache_read_tokens"] == "50"
    assert event["attributes"]["reasoning_tokens"] == "12"
    assert event["attributes"]["reasoning_billed_in_output"] == "true"


def test_codex_sse_event_without_a_completed_kind_is_ignored():
    record = LogRecord(
        time_unix_nano=T0,
        attributes=_attrs(**{"event.name": "codex.sse_event", "event.kind": "response.created"}),
    )
    request = _export(scope_name="codex_otel.log_only", records=[record])

    batch = _decode(request)

    assert batch.events == []
    assert batch.ignored == 1
    assert batch.rejected == 0


def test_codex_non_billing_api_request_is_dropped_not_double_counted():
    """Codex's own `codex.api_request` (HTTP status/duration, no token
    counts) shares a name with the billing row this dialect mints from
    codex.sse_event. Keeping both would insert one real fact row and one
    all-zero one for the same turn.
    """
    record = LogRecord(
        time_unix_nano=T0,
        attributes=_attrs(
            **{"event.name": "codex.api_request", "duration_ms": "12", "attempt": "1"}
        ),
    )
    request = _export(scope_name="codex_otel.log_only", records=[record])

    batch = _decode(request)

    assert batch.events == []
    assert batch.ignored == 1
    assert batch.rejected == 0


def test_codex_metrics_shaped_scope_is_ignored_not_rejected():
    """Codex bundles a metrics-labelled scope into the same /v1/logs export
    when no metrics_exporter is configured; its records carry no `event.name`
    attribute at all and must not count against the dialect as a rejection.
    """
    record = LogRecord(
        time_unix_nano=T0,
        event_name="event otel/src/metrics/client.rs:291",
    )
    request = _export(scope_name="codex_otel::metrics::client", records=[record])

    batch = _decode(request)

    assert batch.events == []
    assert batch.ignored == 1
    assert batch.rejected == 0


# ---------------------------------------------------------------------------
# gemini_cli
#
# Event names genuinely are prefixed (`gemini_cli.api_response`) -- confirmed
# against the real, pinned CLI in
# backend/tests/agent_e2e/test_gemini_cli_container.py -- but two things
# still needed a dialect, both closed by otlp/dialects/gemini_cli.py:
#
#   * usage lives in `input_token_count`/`output_token_count`/
#     `cached_content_token_count`/`thoughts_token_count` on
#     `gemini_cli.api_response`, not the canonical names `enrich.TOKEN_ATTRIBUTES`
#     reads, so every real session priced to zero tokens.
#   * the pre-call `gemini_cli.api_request` and the post-call
#     `gemini_cli.api_response` are two different events, but only a name
#     ending `.api_request` reaches `tokenomics.fact_api_request`
#     (0025_fact_api_request_replacing.sql) -- keeping both under that name
#     would double-insert a row (one real, one all-zero) per turn.
# ---------------------------------------------------------------------------


def test_gemini_cli_api_response_becomes_a_priced_api_request():
    record = LogRecord(
        time_unix_nano=T0,
        attributes=_attrs(
            **{
                "event.name": "gemini_cli.api_response",
                "session.id": "sess-1",
                "model": "gemini-3.5-flash",
                "input_token_count": "400",
                "output_token_count": "20",
                "cached_content_token_count": "100",
                "thoughts_token_count": "30",
            }
        ),
    )
    request = _export(scope_name="gemini-cli", records=[record])

    batch = _decode(request)

    assert len(batch.events) == 1
    event = batch.events[0]
    assert event["event_name"] == "gemini_cli.api_request"
    assert event["attributes"]["input_tokens"] == "400"
    assert event["attributes"]["output_tokens"] == "20"
    assert event["attributes"]["cache_read_tokens"] == "100"
    assert event["attributes"]["reasoning_tokens"] == "30"
    assert event["attributes"]["reasoning_billed_in_output"] == "true"


def test_gemini_cli_pre_call_api_request_is_dropped_not_double_counted():
    record = LogRecord(
        time_unix_nano=T0,
        attributes=_attrs(
            **{
                "event.name": "gemini_cli.api_request",
                "session.id": "sess-1",
                "model": "gemini-3.5-flash",
            }
        ),
    )
    request = _export(scope_name="gemini-cli", records=[record])

    batch = _decode(request)

    assert batch.events == []
    assert batch.ignored == 1
    assert batch.rejected == 0


def test_gemini_cli_strips_response_text():
    """An older release put the full raw HTTP response -- candidates, parts,
    text -- in a `response_text` attribute regardless of `logPrompts`; not on
    this dialect's allowlist, so it never reaches a row on any release.
    """
    record = LogRecord(
        time_unix_nano=T0,
        attributes=_attrs(
            **{
                "event.name": "gemini_cli.api_response",
                "session.id": "sess-1",
                "response_text": '{"candidates":[{"content":{"parts":[{"text":"AGENT"}]}}]}',
            }
        ),
    )
    request = _export(scope_name="gemini-cli", records=[record])

    batch = _decode(request)

    assert len(batch.events) == 1
    assert "response_text" not in batch.events[0]["attributes"]
    assert "AGENT" not in json.dumps(batch.events)


# ---------------------------------------------------------------------------
# qwen_code
#
# Not verified against the real binary -- see otlp/dialects/qwen_code.py's
# module docstring. These tests pin the dialect's documented-from-upstream-
# docs behaviour, the same way the descriptor's own notes disclose the gap,
# rather than a live-confirmed one.
# ---------------------------------------------------------------------------


def test_qwen_code_api_response_becomes_a_priced_api_request():
    record = LogRecord(
        time_unix_nano=T0,
        attributes=_attrs(
            **{
                "event.name": "qwen-code.api_response",
                "session.id": "sess-1",
                "model": "qwen3-coder-plus",
                "input_token_count": "300",
                "output_token_count": "15",
                "cached_content_token_count": "80",
                "thoughts_token_count": "5",
            }
        ),
    )
    request = _export(scope_name="qwen-code", records=[record])

    batch = _decode(request)

    assert len(batch.events) == 1
    event = batch.events[0]
    assert event["event_name"] == "qwen-code.api_request"
    assert event["attributes"]["input_tokens"] == "300"
    assert event["attributes"]["output_tokens"] == "15"
    assert event["attributes"]["cache_read_tokens"] == "80"
    assert event["attributes"]["reasoning_tokens"] == "5"
    assert event["attributes"]["reasoning_billed_in_output"] == "true"


def test_qwen_code_api_request_with_no_tokens_is_dropped_not_double_counted():
    record = LogRecord(
        time_unix_nano=T0,
        attributes=_attrs(
            **{
                "event.name": "qwen-code.api_request",
                "session.id": "sess-1",
                "model": "qwen3-coder-plus",
            }
        ),
    )
    request = _export(scope_name="qwen-code", records=[record])

    batch = _decode(request)

    assert batch.events == []
    assert batch.ignored == 1
    assert batch.rejected == 0


def test_qwen_code_falls_back_to_the_no_dialect_path_outside_its_own_scope():
    """Its event name is already `qwen-code.`-prefixed, so a record whose
    scope this dialect does not claim still reaches a fact row through the
    no-dialect acceptance path -- untouched by the token rename, the same
    fallback `test_event_name_prefix_acceptance_without_a_dialect` exercises
    for dsh/reasonix/codex names.
    """
    record = LogRecord(
        time_unix_nano=T0, attributes=_attrs(**{"event.name": "qwen-code.api_request"})
    )
    request = _export(scope_name="some-other-vendor.events", records=[record])

    batch = _decode(request)

    assert batch.rejected == 0
    assert len(batch.events) == 1
    assert batch.events[0]["event_name"] == "qwen-code.api_request"


# ---------------------------------------------------------------------------
# JSON payload: hex trace/span ids
# ---------------------------------------------------------------------------


def test_json_payload_decodes_hex_trace_and_span_ids():
    hex_trace = "0102030405060708090a0b0c0d0e0f10"
    hex_span = "0102030405060708"
    payload = {
        "resourceLogs": [
            {
                "resource": {"attributes": []},
                "scopeLogs": [
                    {
                        "scope": {"name": "test-scope"},
                        "logRecords": [
                            {
                                "timeUnixNano": str(T0),
                                "eventName": "claude_code.api_request",
                                "traceId": hex_trace,
                                "spanId": hex_span,
                                "attributes": [],
                            }
                        ],
                    }
                ],
            }
        ]
    }

    batch = decode.decode_logs(
        json.dumps(payload).encode("utf-8"), json_payload=True, tenant_id="t1"
    )

    assert len(batch.events) == 1
    assert batch.events[0]["trace_id"] == hex_trace
    assert batch.events[0]["span_id"] == hex_span


# ---------------------------------------------------------------------------
# kvlist_to_dict bounds
# ---------------------------------------------------------------------------


def _deeply_nested(depth: int):
    value = "leaf"
    for _ in range(depth):
        value = {"nested": value}
    return value


def test_kvlist_to_dict_bounds_depth_without_raising():
    result = kvlist_to_dict(_av(_deeply_nested(10)))
    assert isinstance(result, dict)


def test_kvlist_to_dict_bounds_width_without_raising():
    wide = {f"k{i}": i for i in range(200)}
    result = kvlist_to_dict(_av(wide), max_depth=4, max_keys=64)
    assert isinstance(result, dict)
    assert len(result) <= 64


def test_kvlist_to_dict_returns_empty_for_a_non_kvlist_value():
    assert kvlist_to_dict(_av("just a string")) == {}
