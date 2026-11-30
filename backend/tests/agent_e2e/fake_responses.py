"""A fake OpenAI Responses API for the Codex container end-to-end test.

Codex speaks the OpenAI Responses API, not Chat Completions -- confirmed
against the real, pinned CLI (`model_providers.<id>.base_url` pointed at a raw
capture server; see `onboarding/agents/codex.py` and the module docstring on
`test_codex_container.py` for why `OPENAI_BASE_URL` alone is not enough on
this pin) by observing a real `POST /responses` body and its streamed
`response.*` SSE events.

Two things drifted between the Codex release the shell tool was first
verified against and the version pinned here, discovered the same way: the
tool Codex calls to run a command was renamed from `shell` (array `command` +
`workdir`) to `exec_command` (string `cmd` + `workdir`), and the built-in
`openai` provider stopped honouring `OPENAI_BASE_URL` in favour of a
hardcoded WebSocket endpoint -- a custom `[model_providers.*]` entry in
`config.toml` is the only way left to point Codex at a fake endpoint. Turn 1
answers with an `exec_command` function call; turn 2+ answers with a short
text message.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODEL = "gpt-5-codex"
PROMPT = "tokenomics-e2e-prompt-4b7f"
MARKER = "AGENT"

USAGE_TURN1 = {
    "input_tokens": 500,
    "input_tokens_details": {"cached_tokens": 50},
    "output_tokens": 40,
    "output_tokens_details": {"reasoning_tokens": 12},
    "total_tokens": 540,
}
USAGE_TURN2 = {
    "input_tokens": 700,
    "input_tokens_details": {"cached_tokens": 400},
    "output_tokens": 8,
    "output_tokens_details": {"reasoning_tokens": 0},
    "total_tokens": 708,
}

_TEXT_TURN2 = "done"


def _sse(event_type: str, data: dict) -> tuple[str, dict]:
    return (event_type, data)


def _serialise(events: list[tuple[str, dict]]) -> list[bytes]:
    """Stamp the spec's per-stream sequence_number and encode as SSE.

    Goose's serde parser requires it on every event; Codex tolerates absence.
    """
    out = []
    for seq, (event_type, data) in enumerate(events):
        payload = {"type": event_type, "sequence_number": seq, **data}
        out.append(f"event: {event_type}\ndata: {json.dumps(payload)}\n\n".encode())
    return out


def _response_object(
    resp_id: str, status: str, output: list, usage: dict | None, model: str = MODEL
) -> dict:
    return {
        "id": resp_id,
        "object": "response",
        # Goose's Rust client requires created_at; Codex's tolerates its absence.
        "created_at": int(time.time()),
        "status": status,
        "model": model,
        "output": output,
        "usage": usage,
    }


class FakeResponses:
    """A `/responses` double speaking the real OpenAI Responses streaming shape."""

    def __init__(
        self, tool_arguments: dict, *, tool_name: str = "exec_command", model: str = MODEL
    ) -> None:
        # Parameterised for Goose: same wire protocol, different tool name and
        # a model each test's price fixture actually carries.
        self.tool_arguments = tool_arguments
        self.tool_name = tool_name
        self.model = model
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


def _tool_call_events(llm: FakeResponses) -> list[tuple[str, dict]]:
    resp_id = f"resp_{uuid.uuid4().hex[:12]}"
    call_id = f"call_{uuid.uuid4().hex[:12]}"
    item_id = f"item_{uuid.uuid4().hex[:12]}"
    arguments = json.dumps(llm.tool_arguments)
    fn_item = {
        "type": "function_call",
        "id": item_id,
        "call_id": call_id,
        "name": llm.tool_name,
        "arguments": arguments,
        "status": "completed",
    }
    events = [
        _sse(
            "response.created",
            {"response": _response_object(resp_id, "in_progress", [], None, llm.model)},
        ),
        _sse(
            "response.output_item.added",
            {"output_index": 0, "item": {**fn_item, "arguments": ""}},
        ),
    ]
    mid = len(arguments) // 2
    for chunk in (arguments[:mid], arguments[mid:]):
        events.append(
            _sse(
                "response.function_call_arguments.delta",
                {"item_id": item_id, "output_index": 0, "delta": chunk},
            )
        )
    events.append(_sse("response.output_item.done", {"output_index": 0, "item": fn_item}))
    events.append(
        _sse(
            "response.completed",
            {"response": _response_object(resp_id, "completed", [fn_item], USAGE_TURN1, llm.model)},
        )
    )
    return events


def _text_events(llm: FakeResponses) -> list[tuple[str, dict]]:
    resp_id = f"resp_{uuid.uuid4().hex[:12]}"
    item_id = f"item_{uuid.uuid4().hex[:12]}"
    msg_item = {
        "type": "message",
        "id": item_id,
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": _TEXT_TURN2, "annotations": []}],
    }
    created = _response_object(resp_id, "in_progress", [], None, llm.model)
    return [
        _sse("response.created", {"response": created}),
        _sse(
            "response.output_item.added",
            {"output_index": 0, "item": {**msg_item, "content": []}},
        ),
        _sse(
            "response.output_text.delta",
            {"item_id": item_id, "output_index": 0, "content_index": 0, "delta": _TEXT_TURN2},
        ),
        _sse("response.output_item.done", {"output_index": 0, "item": msg_item}),
        _sse(
            "response.completed",
            {
                "response": _response_object(
                    resp_id, "completed", [msg_item], USAGE_TURN2, llm.model
                )
            },
        ),
    ]


def _make_handler(llm: FakeResponses) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, fmt: str, *args) -> None:
            pass

        def do_GET(self) -> None:
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            if not self.path.rstrip("/").endswith("/responses"):
                self.send_response(404)
                self.end_headers()
                return

            try:
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError:
                payload = {}
            # Every Codex turn -- main loop and any side call alike -- carries
            # its full function-tool set on this pin, so a tool-bearing request
            # is simply "the next turn" rather than needing the aux/main split
            # `fake_llm.py` and `fake_anthropic.py` need.
            function_tools = [
                t for t in (payload.get("tools") or []) if t.get("type") == "function"
            ]
            if function_tools:
                llm.record(payload)
                turn = llm.next_turn()
                events = _serialise(_tool_call_events(llm) if turn == 1 else _text_events(llm))
            else:
                events = _serialise(_text_events(llm))

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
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
