"""A fake Anthropic Messages API for the Claude Code container end-to-end test.

Claude Code speaks the real Anthropic wire protocol: `POST /v1/messages` with
`anthropic-beta`/`anthropic-version`/`x-api-key` headers and an SSE response of
named events (`message_start`, `content_block_start/delta/stop`,
`message_delta`, `message_stop`). Confirmed against the real, pinned CLI
(`ANTHROPIC_BASE_URL` pointed at a raw capture server) rather than assumed:
Claude Code always makes a `tools`-bearing request for its main loop, and a
handful of tool-less side calls (a "quick classify" or similar) ahead of it
that must be answered but never counted -- the same shape `fake_llm.py`
handles for dsh's title-generation call.

Turn 1 answers with a `tool_use` block for the `Bash` tool (Claude Code's own
built-in tool name and schema -- `{"command": ..., "description": ...}` --
captured verbatim from a real request body); turn 2+ answers with a short
text message and `stop_reason: "end_turn"`.
"""

from __future__ import annotations

import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODEL = "claude-opus-5"
# Distinctive enough that a substring match in a captured payload cannot be a
# coincidence -- used to assert the backend never stores prompt text.
PROMPT = "tokenomics-e2e-prompt-9c1a"
MARKER = "AGENT"

USAGE_TURN1 = {
    "input_tokens": 120,
    "output_tokens": 30,
    "cache_creation_input_tokens": 40,
    "cache_read_input_tokens": 15,
}
USAGE_TURN2 = {
    "input_tokens": 200,
    "output_tokens": 10,
    "cache_creation_input_tokens": 0,
    "cache_read_input_tokens": 150,
}

_TEXT_TURN2 = "done"


def _sse(event: str, data: dict) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()


class FakeAnthropic:
    """A `/v1/messages` double speaking the real Anthropic streaming shape.

    `tool_arguments` is a constructor parameter, not a module constant, the
    same way `fake_llm.FakeLLM` takes it: the container test decides what the
    Bash tool is asked to do.
    """

    def __init__(self, tool_arguments: dict) -> None:
        self.tool_arguments = tool_arguments
        self.requests: list[dict] = []
        self._lock = threading.Lock()
        self._turn = 0

        handler = _make_handler(self)
        self._server = ThreadingHTTPServer(("0.0.0.0", 0), handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def port(self) -> int:
        return self._server.server_address[1]

    def next_turn(self) -> int:
        with self._lock:
            self._turn += 1
            return self._turn

    def record(self, body: dict) -> None:
        with self._lock:
            self.requests.append(body)

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def _tool_use_events(llm: FakeAnthropic) -> list[bytes]:
    call_id = f"toolu_{uuid.uuid4().hex[:12]}"
    arguments = json.dumps(llm.tool_arguments)
    events = [
        _sse(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": f"msg_{uuid.uuid4().hex[:12]}",
                    "type": "message",
                    "role": "assistant",
                    "model": MODEL,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": USAGE_TURN1,
                },
            },
        ),
        _sse(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "tool_use", "id": call_id, "name": "Bash", "input": {}},
            },
        ),
        _sse("ping", {"type": "ping"}),
    ]
    # Split into a couple of chunks -- fine-grained input streaming, like the
    # real API does -- so the harness's incremental-JSON parser is exercised
    # rather than a single complete blob.
    mid = len(arguments) // 2
    for chunk in (arguments[:mid], arguments[mid:]):
        events.append(
            _sse(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "input_json_delta", "partial_json": chunk},
                },
            )
        )
    events.append(_sse("content_block_stop", {"type": "content_block_stop", "index": 0}))
    events.append(
        _sse(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                "usage": {"output_tokens": USAGE_TURN1["output_tokens"]},
            },
        )
    )
    events.append(_sse("message_stop", {"type": "message_stop"}))
    return events


def _text_events() -> list[bytes]:
    events = [
        _sse(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": f"msg_{uuid.uuid4().hex[:12]}",
                    "type": "message",
                    "role": "assistant",
                    "model": MODEL,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": USAGE_TURN2,
                },
            },
        ),
        _sse(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
        ),
        _sse(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": _TEXT_TURN2},
            },
        ),
        _sse("content_block_stop", {"type": "content_block_stop", "index": 0}),
        _sse(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": USAGE_TURN2["output_tokens"]},
            },
        ),
        _sse("message_stop", {"type": "message_stop"}),
    ]
    return events


def _make_handler(llm: FakeAnthropic) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        # HTTP/1.0: the response closes the connection itself once
        # `message_stop` is written, rather than requiring a Content-Length
        # this handler cannot know ahead of a streamed body -- see
        # `fake_llm.py`'s handler for the same reasoning.
        protocol_version = "HTTP/1.0"

        def log_message(self, fmt: str, *args) -> None:
            pass

        def do_GET(self) -> None:
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError:
                payload = {}

            # Claude Code makes tool-less side calls (title/summary generation)
            # ahead of the main loop; only a `tools`-bearing request is a real
            # turn -- see the module docstring.
            is_main_turn = bool(payload.get("tools"))
            if is_main_turn:
                llm.record(payload)
                turn = llm.next_turn()
            events = _tool_use_events(llm) if (is_main_turn and turn == 1) else _text_events()

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("anthropic-request-id", f"req_{uuid.uuid4().hex[:16]}")
            self.end_headers()
            for chunk in events:
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, OSError):
                    return
            try:
                self.wfile.flush()
            except OSError:
                pass

    return Handler
