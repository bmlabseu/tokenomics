"""A fake OpenAI-compatible LLM for the container end-to-end tests.

dsh and Reasonix both speak the OpenAI chat-completions wire protocol (SSE
deltas, a trailing usage chunk). Running a real DeepSeek model would make the
test flaky and billed; this stands in for one, deterministically, so the
container tests exercise the *harness's* usage parsing (the thing genuinely at
risk here -- see `translate.ts`/`openai.go`) without depending on a live
model.

Turn 1 always answers with a tool call; turn 2+ always answers with a short
text message and `finish_reason: "stop"`. That is enough to drive one
bash/write_file round trip end to end.

Not every request that lands here is the agent loop, though: dsh generates a
session title from a separate, tool-less completion call before the main
loop starts, and other harnesses may make similar side calls. Those are
told apart by the absence of a `tools` field on the request -- the agent
loop always sends its tool schema so the model can call one -- and answered
with a short, harmless, *usage-free* completion. Omitting usage matters:
attaching it would make the dialect mint a real `*.api_request` row for a
call this test never asked for, throwing off the "exactly 2 rows" fact-table
assertion for a reason that has nothing to do with what is under test. Only
the agent-loop calls are counted in `.requests`/the turn counter.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODEL = "deepseek-v4-flash"
# Distinctive enough that a substring match in a captured payload cannot be a
# coincidence -- used to assert the backend never stores prompt text.
PROMPT = "tokenomics-e2e-prompt-7f3c"
MARKER = "AGENT"

USAGE_TURN1 = {
    "prompt_tokens": 120,
    "completion_tokens": 30,
    "total_tokens": 150,
    "prompt_cache_hit_tokens": 20,
    "prompt_cache_miss_tokens": 100,
    "prompt_tokens_details": {"cached_tokens": 20},
    "completion_tokens_details": {"reasoning_tokens": 5},
}
USAGE_TURN2 = {
    "prompt_tokens": 200,
    "completion_tokens": 10,
    "total_tokens": 210,
    "prompt_cache_hit_tokens": 150,
    "prompt_cache_miss_tokens": 50,
    "prompt_tokens_details": {"cached_tokens": 150},
    "completion_tokens_details": {"reasoning_tokens": 0},
}

_TEXT_TURN2 = "done"


def _chunk_id() -> str:
    return f"chatcmpl-{int(time.time() * 1000)}"


class FakeLLM:
    """An OpenAI-compatible `/models` + `/chat/completions` double.

    `tool_name`/`tool_arguments` are constructor parameters because dsh's bash
    tool and Reasonix's write_file tool take different argument shapes; each
    test wires up the one its harness actually calls.
    """

    def __init__(self, tool_name: str, tool_arguments: dict, model: str = MODEL) -> None:
        self.tool_name = tool_name
        self.tool_arguments = tool_arguments
        # Overridable because derived cost is looked up as (provider, model):
        # an agent that reports provider "openai" needs a model the openai
        # price book actually carries for the e2e cost assertion to be > 0.
        self.model = model
        self.requests: list[dict] = []
        self._lock = threading.Lock()
        self._chat_count = 0

        handler = _make_handler(self)
        self._server = ThreadingHTTPServer(("0.0.0.0", 0), handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def port(self) -> int:
        return self._server.server_address[1]

    def next_turn(self) -> int:
        with self._lock:
            self._chat_count += 1
            return self._chat_count

    def record(self, body: dict) -> None:
        with self._lock:
            self.requests.append(body)

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def _sse(payload: dict) -> bytes:
    return f"data: {json.dumps(payload)}\n\n".encode()


def _tool_call_stream(llm: FakeLLM) -> list[bytes]:
    base = {"object": "chat.completion.chunk", "created": int(time.time()), "model": llm.model}
    arguments = json.dumps(llm.tool_arguments)
    chunks = [
        # A reasoning delta ahead of the tool call, not just decoration: a
        # provider named/labelled "deepseek" makes both harnesses select the
        # DeepSeek-thinking reasoning protocol, which expects a model to think
        # before it acts. Skipping this made Reasonix flag the response
        # "missing reasoning" and silently retry the whole turn from scratch
        # -- as a fresh, historyless request -- rather than ever calling the
        # tool, which is what USAGE_TURN1's nonzero reasoning_tokens already
        # implied should be here.
        {
            **base,
            "id": _chunk_id(),
            "choices": [
                {
                    "index": 0,
                    "delta": {"reasoning_content": "checking the marker file"},
                    "finish_reason": None,
                }
            ],
        },
        {
            **base,
            "id": _chunk_id(),
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": llm.tool_name, "arguments": ""},
                            }
                        ]
                    },
                    "finish_reason": None,
                }
            ],
        },
        {
            **base,
            "id": _chunk_id(),
            "choices": [
                {
                    "index": 0,
                    "delta": {"tool_calls": [{"index": 0, "function": {"arguments": arguments}}]},
                    "finish_reason": None,
                }
            ],
        },
        {
            **base,
            "id": _chunk_id(),
            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
        },
        {**base, "id": _chunk_id(), "choices": [], "usage": USAGE_TURN1},
    ]
    return [_sse(chunk) for chunk in chunks] + [b"data: [DONE]\n\n"]


def _text_stream(llm: FakeLLM) -> list[bytes]:
    base = {"object": "chat.completion.chunk", "created": int(time.time()), "model": llm.model}
    chunks = [
        {
            **base,
            "id": _chunk_id(),
            "choices": [{"index": 0, "delta": {"content": _TEXT_TURN2}, "finish_reason": None}],
        },
        {
            **base,
            "id": _chunk_id(),
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        },
        {**base, "id": _chunk_id(), "choices": [], "usage": USAGE_TURN2},
    ]
    return [_sse(chunk) for chunk in chunks] + [b"data: [DONE]\n\n"]


def _auxiliary_stream(llm: FakeLLM) -> list[bytes]:
    """A side call answered with no usage at all -- see the module docstring."""
    base = {"object": "chat.completion.chunk", "created": int(time.time()), "model": llm.model}
    chunks = [
        {
            **base,
            "id": _chunk_id(),
            "choices": [{"index": 0, "delta": {"content": "session"}, "finish_reason": None}],
        },
        {
            **base,
            "id": _chunk_id(),
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        },
    ]
    return [_sse(chunk) for chunk in chunks] + [b"data: [DONE]\n\n"]


def _non_stream_auxiliary_response(llm: FakeLLM) -> dict:
    return {
        "id": _chunk_id(),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": llm.model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "session"},
                "finish_reason": "stop",
            }
        ],
    }


def _non_stream_response(llm: FakeLLM, turn: int) -> dict:
    if turn == 1:
        return {
            "id": _chunk_id(),
            "object": "chat.completion",
            "created": int(time.time()),
            "model": llm.model,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": llm.tool_name,
                                    "arguments": json.dumps(llm.tool_arguments),
                                },
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": USAGE_TURN1,
        }
    return {
        "id": _chunk_id(),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": llm.model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": _TEXT_TURN2},
                "finish_reason": "stop",
            }
        ],
        "usage": USAGE_TURN2,
    }


def _read_chunked(rfile) -> bytes:
    """Decode a `Transfer-Encoding: chunked` request body.

    Some OpenAI-compatible HTTP clients stream a chat-completions POST
    without a Content-Length; `http.server` does not decode that for
    requests, so it is done by hand -- see `capture.py`'s copy of this for
    the exporter call where it was first observed.
    """
    chunks = []
    while True:
        size_line = rfile.readline().strip()
        if not size_line:
            continue
        size = int(size_line.split(b";", 1)[0], 16)
        if size == 0:
            while rfile.readline() not in (b"\r\n", b"\n", b""):
                continue
            break
        chunks.append(rfile.read(size))
        rfile.readline()
    return b"".join(chunks)


def _read_body(handler: BaseHTTPRequestHandler) -> bytes:
    if (handler.headers.get("Transfer-Encoding") or "").lower() == "chunked":
        return _read_chunked(handler.rfile)
    length = int(handler.headers.get("Content-Length") or 0)
    return handler.rfile.read(length) if length else b""


def _make_handler(llm: FakeLLM) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, fmt: str, *args) -> None:
            pass

        def do_GET(self) -> None:
            if self.path.rstrip("/").endswith("/models"):
                body = json.dumps(
                    {"object": "list", "data": [{"id": llm.model, "object": "model"}]}
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            raw = _read_body(self)
            if not self.path.rstrip("/").endswith("/chat/completions"):
                self.send_response(404)
                self.end_headers()
                return

            try:
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError:
                payload = {}
            stream = bool(payload.get("stream", True))
            is_main_turn = bool(payload.get("tools"))

            if not is_main_turn:
                if stream:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    for chunk in _auxiliary_stream(llm):
                        self.wfile.write(chunk)
                    try:
                        self.wfile.flush()
                    except OSError:
                        pass
                else:
                    body = json.dumps(_non_stream_auxiliary_response(llm)).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                return

            llm.record(payload)
            turn = llm.next_turn()

            if not stream:
                body = json.dumps(_non_stream_response(llm, turn)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            chunks = _tool_call_stream(llm) if turn == 1 else _text_stream(llm)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            for chunk in chunks:
                self.wfile.write(chunk)
            try:
                self.wfile.flush()
            except OSError:
                pass

    return Handler
