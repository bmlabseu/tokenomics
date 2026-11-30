"""DeepSeek Harness (dsh): OTLP/HTTP logs, one LogRecord per session event.

dsh emits a generic event stream -- `assistant/message`, `tool/call`,
`tool/result`, `user/message`, `turn/start`, `request/context`, and more we
have not seen yet -- with the actual payload as a structured `body` rather
than flat attributes. Shapes that carry billed usage, a tool action, or the
turn/step timing skeleton the per-session panel reads (see
`clickhouse/migrations/0022_session_step_aggregates.sql`) are worth a row;
everything else is acknowledged and dropped, which is why `normalise` returns
None far more often than it returns a Canonical.
"""

from __future__ import annotations

from otlp.dialects.base import Canonical


class DshDialect:
    tool = "dsh"

    def matches(self, scope_name: str, resource: dict[str, str]) -> bool:
        return scope_name.startswith("@deepseek-ai/dsh-session-telemetry-otel") or (
            resource.get("service.name") == "deepseek-harness"
        )

    def normalise(self, record, attributes: dict[str, str], body: object) -> Canonical | None:
        event_type = attributes.get("event.type", "")
        if not isinstance(body, dict):
            return None

        if event_type == "assistant/message":
            return self._api_request(attributes, body)
        if event_type == "tool/call":
            return self._tool_call(attributes, body)
        if event_type == "tool/result":
            return self._tool_result(attributes, body)
        if event_type == "turn/start":
            return self._turn(attributes, body, "dsh.turn_start")
        if event_type == "turn/end":
            return self._turn(attributes, body, "dsh.turn_end")
        if event_type == "step/start":
            return self._step(attributes, body, "dsh.step_start")
        if event_type == "step/end":
            return self._step(attributes, body, "dsh.step_end")
        if event_type == "assistant/chunk":
            return self._first_token(attributes, body)
        if event_type == "request/context":
            return self._request_context(attributes, body)
        # user/message and anything else carry nothing we bill or attribute on.
        return None

    def _turn(self, attributes: dict[str, str], body: dict, event_name: str) -> Canonical:
        return Canonical(
            event_name,
            {
                "session.id": attributes.get("session.id", ""),
                "turn": str(body.get("turn", "")),
            },
        )

    def _step(self, attributes: dict[str, str], body: dict, event_name: str) -> Canonical:
        return Canonical(
            event_name,
            {
                "session.id": attributes.get("session.id", ""),
                "turn": str(body.get("turn", "")),
                "step": str(body.get("step", "")),
            },
        )

    def _first_token(self, attributes: dict[str, str], body: dict) -> Canonical | None:
        # `assistant/chunk` reaches us once per (turn, step) already (dsh's
        # own coordinator drops every later chunk before export); the plugin
        # (agent/adapters/dsh-tokenomics.mjs) additionally only sets `firstToken`
        # true when that one chunk is itself token-bearing (isTokenDelta).
        # Anything else -- a heartbeat, an empty tool-call-delta frame -- is
        # not a first-token event and is dropped here, not stored as one.
        if not body.get("firstToken"):
            return None
        return Canonical(
            "dsh.first_token",
            {
                "session.id": attributes.get("session.id", ""),
                "turn": str(body.get("turn", "")),
                "step": str(body.get("step", "")),
            },
        )

    def _request_context(self, attributes: dict[str, str], body: dict) -> Canonical:
        context_window = body.get("contextWindow")
        return Canonical(
            "dsh.request_context",
            {
                "session.id": attributes.get("session.id", ""),
                "provider": str(body.get("provider", "")),
                "model": str(body.get("model", "")),
                # Absent (no route advertises a window) is a real state, not a
                # missing value -- "" rather than "0", so a reader cannot
                # mistake it for an advertised zero-token window.
                "context_window": str(int(context_window)) if context_window is not None else "",
            },
        )

    def _api_request(self, attributes: dict[str, str], body: dict) -> Canonical | None:
        usage = body.get("usage")
        if not isinstance(usage, dict):
            # No usage means nothing billed; the message itself is not kept
            # because we do not store assistant content (CLAUDE.md #9).
            return None

        # The real wire body (checked against a live dsh 0.1.1-rc.2 run, in
        # backend/tests/agent_e2e/test_dsh_container.py) puts `source`
        # directly on the assistant/message body, not nested under a
        # `message` key -- against that shape this used to read an empty
        # dict every time, so `model` came back "" and the row was never
        # priced. `message.source` is kept as a fallback rather than removed,
        # in case a future release nests it the way this originally assumed.
        source = body.get("source")
        if not isinstance(source, dict):
            message = body.get("message") if isinstance(body.get("message"), dict) else {}
            source = message.get("source") if isinstance(message.get("source"), dict) else {}
        session_id = attributes.get("session.id", "")
        event_seq = attributes.get("event.seq", "")

        return Canonical(
            "dsh.api_request",
            {
                "session.id": session_id,
                "model": str(source.get("model", "")),
                "provider": str(source.get("provider", "")),
                "input_tokens": str(usage.get("inputTokens", 0)),
                "output_tokens": str(usage.get("outputTokens", 0)),
                # inputTokens already excludes cache hits; these are additive,
                # not overlapping, with the input figure above.
                "cache_read_tokens": str(usage.get("cacheReadTokens", 0)),
                "cache_creation_tokens": str(usage.get("cacheWriteTokens", 0)),
                "reasoning_tokens": str(usage.get("reasoningTokens", 0)),
                # DeepSeek's completion_tokens already includes reasoning; see
                # enrich.enrich_event for why pricing must not double-count it.
                "reasoning_billed_in_output": "true",
                "request_id": f"{session_id}:{event_seq}",
                "turn": str(body.get("turn", "")),
                "step": str(body.get("step", "")),
                "interrupted": "true" if body.get("interrupted") else "false",
            },
        )

    def _tool_call(self, attributes: dict[str, str], body: dict) -> Canonical | None:
        name = body.get("name")
        if not name:
            return None
        return Canonical(
            "dsh.tool_call",
            {
                "session.id": attributes.get("session.id", ""),
                "tool_name": str(name),
                "call_id": str(body.get("callId", "")),
                "turn": str(body.get("turn", "")),
                "step": str(body.get("step", "")),
            },
        )

    def _tool_result(self, attributes: dict[str, str], body: dict) -> Canonical | None:
        return Canonical(
            "dsh.tool_result",
            {
                "session.id": attributes.get("session.id", ""),
                "success": "false" if body.get("error") else "true",
                "call_id": str(body.get("callId", "")),
                "turn": str(body.get("turn", "")),
                "step": str(body.get("step", "")),
            },
        )
