"""A fake Gemini generateContent API for the Gemini CLI container end-to-end test.

Gemini CLI reads `GOOGLE_GEMINI_BASE_URL` for the model API (confirmed by
grepping the installed `@google/genai` client for the env var, then observing
real traffic against a raw capture server) and calls two endpoints: a
tool-less `POST /v1beta/models/<model>:generateContent` "routing classifier"
side call ahead of every turn (answered here, never counted -- the same
aux-call shape `fake_llm.py` and `fake_anthropic.py` handle for their own
vendors), and the real turn at
`POST /v1beta/models/<model>:streamGenerateContent?alt=sse`, whose body is a
plain sequence of `data: <json>\\n\\n` chunks -- unlike Anthropic and OpenAI,
Gemini's stream carries no named `event:` line.

Turn 1 answers with a `functionCall` part for `run_shell_command` (Gemini
CLI's own tool name and argument shape -- `{"command": ..., "description":
...}` -- captured verbatim from a real request); turn 2+ answers with a short
text part.
"""

from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Gemini CLI picks the model for the main turn itself, via an internal
# "routing classifier" side call this fake also has to answer -- so the model
# actually requested is read back off the URL path rather than assumed. See
# `FakeGemini.model_used`.
_MODEL_IN_PATH = re.compile(r"/models/([^:/]+):")
PROMPT = "tokenomics-e2e-prompt-2d8e"
MARKER = "AGENT"

USAGE_TURN1 = {
    "promptTokenCount": 400,
    "candidatesTokenCount": 20,
    "totalTokenCount": 450,
    "thoughtsTokenCount": 30,
    "cachedContentTokenCount": 100,
}
USAGE_TURN2 = {
    "promptTokenCount": 500,
    "candidatesTokenCount": 5,
    "totalTokenCount": 505,
    "thoughtsTokenCount": 0,
    "cachedContentTokenCount": 300,
}

_TEXT_TURN2 = "done"


class FakeGemini:
    """A `:generateContent` / `:streamGenerateContent` double.

    `tool_arguments` mirrors `fake_llm.FakeLLM` and `fake_anthropic.FakeAnthropic`:
    the container test decides what `run_shell_command` is asked to do.
    """

    def __init__(self, tool_arguments: dict) -> None:
        self.tool_arguments = tool_arguments
        self.requests: list[dict] = []
        # The model name the CLI's own routing classifier picked for the main
        # turn -- read off the request path, not assumed. None until the
        # first streamGenerateContent call lands.
        self.model_used: str | None = None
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


def _classifier_response() -> bytes:
    """Answers the routing classifier's side call. Its schema has moved between
    Gemini CLI releases (`reasoning`/`model_choice` vs. `complexity_reasoning`/
    `complexity_score`); the harness falls back to a default route on a schema
    mismatch rather than failing the turn, so an exact match is not required
    for the test to pass -- only that some JSON comes back.
    """
    body = {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [
                        {
                            "text": json.dumps(
                                {
                                    "reasoning": "single tool call",
                                    "model_choice": "flash",
                                    "complexity_reasoning": "single tool call",
                                    "complexity_score": 1,
                                }
                            )
                        }
                    ],
                },
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 50,
            "candidatesTokenCount": 10,
            "totalTokenCount": 60,
        },
    }
    return json.dumps(body).encode()


def _final_candidate() -> dict:
    return {"content": {"role": "model", "parts": []}, "finishReason": "STOP", "index": 0}


def _tool_call_chunks(llm: FakeGemini, model: str) -> list[dict]:
    return [
        {
            "candidates": [
                {
                    "content": {
                        "role": "model",
                        "parts": [
                            {
                                "functionCall": {
                                    "name": "run_shell_command",
                                    "args": llm.tool_arguments,
                                }
                            }
                        ],
                    },
                    "index": 0,
                }
            ],
        },
        {
            "candidates": [_final_candidate()],
            "usageMetadata": USAGE_TURN1,
            "modelVersion": model,
        },
    ]


def _text_chunks(model: str) -> list[dict]:
    return [
        {
            "candidates": [
                {"content": {"role": "model", "parts": [{"text": _TEXT_TURN2}]}, "index": 0}
            ],
        },
        {
            "candidates": [_final_candidate()],
            "usageMetadata": USAGE_TURN2,
            "modelVersion": model,
        },
    ]


def _make_handler(llm: FakeGemini) -> type[BaseHTTPRequestHandler]:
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
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError:
                payload = {}

            if ":streamGenerateContent" in self.path:
                llm.record(payload)
                turn = llm.next_turn()
                match = _MODEL_IN_PATH.search(self.path)
                model = match.group(1) if match else "unknown"
                llm.model_used = model
                chunks = _tool_call_chunks(llm, model) if turn == 1 else _text_chunks(model)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                for chunk in chunks:
                    try:
                        self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                    except (BrokenPipeError, OSError):
                        return
                try:
                    self.wfile.flush()
                except OSError:
                    pass
                return

            if ":generateContent" in self.path:
                body = _classifier_response()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            self.send_response(404)
            self.end_headers()

    return Handler
