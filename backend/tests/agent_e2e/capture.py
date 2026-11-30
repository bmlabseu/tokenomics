"""A fake Tokenomics backend that records exactly what the agent sent, unread.

The container tests need to assert on the *bytes* the hook and the sidecar put
on the wire -- gzip or not, whatever Content-Type the exporter chose -- and
then replay those same bytes through the real receiver. Parsing them here
would risk normalising away exactly the wire-shape bug this test exists to
catch, so `Capture` stores every request verbatim and lets the test decide
what to do with it.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SESSION_CONTEXT_PATH = "/api/v1/ingest/session-context"
LOGS_PATH = "/v1/logs"
# Accepted so a real OTLP exporter's traces/metrics batches do not error out
# the agent under test (Goose exports both); the real receiver's own /v1/
# traces and /v1/metrics endpoints do the same accept-and-discard-or-decode
# dance -- capturing the raw bytes here is what lets a test inspect exactly
# what a real binary put on the wire, which is the whole point of a container
# test over a unit test.
TRACES_PATH = "/v1/traces"
METRICS_PATH = "/v1/metrics"


@dataclass
class CapturedRequest:
    path: str
    headers: dict[str, str]
    body: bytes

    def _header(self, name: str) -> str | None:
        """Case-insensitive lookup.

        HTTP headers are case-insensitive by spec, but `headers` here is a
        plain dict keyed by whatever case the client actually sent -- and
        Codex's Rust OTLP exporter sends lowercase `content-type`, not the
        `Content-Type` this used to look up verbatim. That mismatch made
        every real Codex OTLP body default to "application/json" and get
        handed to `json.loads` as bytes it cannot decode, a false negative
        this test exists to catch rather than paper over -- see
        test_codex_container.py.
        """
        target = name.lower()
        for key, value in self.headers.items():
            if key.lower() == target:
                return value
        return None

    @property
    def content_type(self) -> str:
        return self._header("Content-Type") or "application/json"

    @property
    def content_encoding(self) -> str | None:
        return self._header("Content-Encoding")


@dataclass
class Capture:
    requests: list[CapturedRequest] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _server: ThreadingHTTPServer | None = field(default=None, repr=False)
    _thread: threading.Thread | None = field(default=None, repr=False)

    def start(self) -> None:
        handler = _make_handler(self)
        self._server = ThreadingHTTPServer(("0.0.0.0", 0), handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def port(self) -> int:
        assert self._server is not None
        return self._server.server_address[1]

    def add(self, request: CapturedRequest) -> None:
        with self._lock:
            self.requests.append(request)

    def by_path(self, path: str) -> list[CapturedRequest]:
        return [r for r in self.requests if r.path == path]

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)


def _read_chunked(rfile) -> bytes:
    """Decode a `Transfer-Encoding: chunked` request body.

    Node's OTLP HTTP exporter streams its export POST without a
    Content-Length -- chunked instead -- so a handler that only reads
    `Content-Length` bytes silently captures an empty body. `http.server`
    does not decode this on the request side (only `http.client` does, and
    only for responses), so it is done by hand here.
    """
    chunks = []
    while True:
        size_line = rfile.readline().strip()
        if not size_line:
            continue
        size = int(size_line.split(b";", 1)[0], 16)
        if size == 0:
            # Trailing headers (rare, usually none) end with a blank line.
            while rfile.readline() not in (b"\r\n", b"\n", b""):
                continue
            break
        chunks.append(rfile.read(size))
        rfile.readline()  # the CRLF terminating this chunk's data
    return b"".join(chunks)


def _read_body(handler: BaseHTTPRequestHandler) -> bytes:
    if (handler.headers.get("Transfer-Encoding") or "").lower() == "chunked":
        return _read_chunked(handler.rfile)
    length = int(handler.headers.get("Content-Length") or 0)
    return handler.rfile.read(length) if length else b""


def _record_count(body: bytes) -> int:
    """Best-effort count of `records` for the response's `accepted` field.

    Purely cosmetic -- the hook only reads whether the request was 2xx and
    whether a `policy` key came back -- but a plausible count keeps this
    double honest for anyone reading a captured log by hand.
    """
    try:
        payload = json.loads(body.decode("utf-8"))
        records = payload.get("records")
        return len(records) if isinstance(records, list) else 0
    except (ValueError, AttributeError):
        return 0


def _make_handler(capture: Capture) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, fmt: str, *args) -> None:
            pass

        def do_POST(self) -> None:
            raw = _read_body(self)
            headers = dict(self.headers.items())
            capture.add(CapturedRequest(path=self.path, headers=headers, body=raw))

            if self.path == LOGS_PATH:
                body = b"{}"
                self.send_response(200)
            elif self.path in (TRACES_PATH, METRICS_PATH):
                # Matches the real receiver's own response shape for these two
                # signals closely enough for an OTLP exporter to consider the
                # export successful and not retry it forever.
                body = b""
                self.send_response(200)
            elif self.path == SESSION_CONTEXT_PATH:
                body = json.dumps({"accepted": _record_count(raw), "policy": {}}).encode()
                self.send_response(202)
            else:
                self.send_response(404)
                self.end_headers()
                return

            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Handler
