"""The Reasonix runtime sidecar: extension-protocol handshake and usage export.

Reasonix carries no token usage on its shell-hook payloads at all -- only the
extension protocol's `provider.response` event has it, delivered over stdio
JSON-RPC to a separate helper process. These tests drive that helper exactly
as the host would: initialize, initialized, an intercept, two events, then a
bounded shutdown -- and check that the exported OTLP body decodes with the
real protobuf, carries no prompt/response text, and that a delivery failure
spools instead of losing the row.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from google.protobuf import json_format
from opentelemetry.proto.collector.logs.v1 import logs_service_pb2

SIDECAR = (
    Path(__file__).resolve().parents[2]
    / "agent"
    / "adapters"
    / "reasonix-tokenomics"
    / "bin"
    / "tokenomics-reasonix-sidecar.py"
)

CONFIG_TOML = """\
default_model = "fake"

[[providers]]
name = "fake"
kind = "openai"
base_url = "http://deepseek.test"
models = ["deepseek-v4-flash"]
default = "deepseek-v4-flash"
api_key_env = "X"
"""


class _RecordingHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        self.server.requests.append(
            {"path": self.path, "headers": dict(self.headers), "body": body}
        )
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, fmt, *args):  # silence default stderr logging
        pass


@pytest.fixture
def recording_server():
    server = HTTPServer(("127.0.0.1", 0), _RecordingHandler)
    server.requests = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join(timeout=5)


def _reasonix_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text(CONFIG_TOML)
    return home


def _write_line(proc: subprocess.Popen, message: dict) -> None:
    proc.stdin.write(json.dumps(message) + "\n")
    proc.stdin.flush()


def _read_line(proc: subprocess.Popen, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        line = proc.stdout.readline()
        if line:
            return json.loads(line)
    raise TimeoutError("sidecar did not respond in time")


def _spawn(env: dict) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, str(SIDECAR)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        text=True,
        bufsize=1,
    )


ALL_INTERCEPTS = {
    "agent.before_start",
    "provider.request",
    "provider.response",
    "session.start",
    "session.end",
    "tool.before",
    "tool.after",
}


def _intercept(proc: subprocess.Popen, msg_id: int, event: str, payload: dict) -> dict:
    """Send one blocking `extension/intercept` and check it answers `continue`
    well inside the host's budget -- this sidecar never blocks or replaces."""
    _write_line(
        proc,
        {
            "jsonrpc": "2.0",
            "id": msg_id,
            "method": "extension/intercept",
            "params": {"event": event, "seq": msg_id, "payload": payload, "timeoutMillis": 5000},
        },
    )
    start = time.monotonic()
    response = _read_line(proc, timeout=1.0)
    assert time.monotonic() - start < 1.0
    assert response["id"] == msg_id
    assert response["result"] == {"decision": "continue"}
    return response


def _notify_event(proc: subprocess.Popen, event: str, payload: dict) -> None:
    _write_line(
        proc,
        {
            "jsonrpc": "2.0",
            "method": "extension/event",
            "params": {"event": event, "payload": payload},
        },
    )


def _initialize(proc: subprocess.Popen) -> dict:
    _write_line(
        proc,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "extension/initialize",
            "params": {
                "protocolVersion": "2",
                "protocolId": "reasonix.extension.v2",
                "manifest": {"intercepts": sorted(ALL_INTERCEPTS)},
                "session": {
                    "sessionId": "s1",
                    "workspaceRoot": "/tmp/does-not-exist",
                    "generation": 1,
                },
                "capabilities": {
                    "contentRefs": False,
                    "uiHost": "headless",
                    "protocolVersion": "2",
                },
            },
        },
    )
    init_response = _read_line(proc)
    assert init_response["id"] == 1
    result = init_response["result"]
    assert result["stateSchemaVersion"] == 0
    assert set(result["subscriptions"]) <= ALL_INTERCEPTS

    _write_line(proc, {"jsonrpc": "2.0", "method": "extension/initialized", "params": {}})
    return result


def _shutdown(proc: subprocess.Popen, msg_id: int) -> None:
    _write_line(
        proc,
        {
            "jsonrpc": "2.0",
            "id": msg_id,
            "method": "extension/shutdown",
            "params": {"timeoutMillis": 2000},
        },
    )
    shutdown_response = _read_line(proc)
    assert shutdown_response["id"] == msg_id
    assert shutdown_response["result"] == {"accepted": True}
    proc.stdin.close()


def _run_one_full_session(proc: subprocess.Popen) -> None:
    _initialize(proc)
    _intercept(proc, 2, "agent.before_start", {})

    _notify_event(proc, "agent.before_start", {"model": "fake", "toolCount": 3, "sessionId": "s1"})

    _intercept(proc, 3, "provider.request", {"request": {}})
    _notify_event(proc, "provider.request", {"request": {}})

    _notify_event(
        proc,
        "provider.response",
        {
            "text": "SECRET_TEXT",
            "reasoning": "SECRET_REASONING",
            "usage": {
                "promptTokens": 120,
                "completionTokens": 30,
                "totalTokens": 150,
                "cacheHitTokens": 20,
                "cacheMissTokens": 100,
                "reasoningTokens": 5,
                "finishReason": "stop",
            },
        },
    )

    _shutdown(proc, 4)


def test_usage_is_exported_as_otlp_logs_without_prompt_content(tmp_path, recording_server):
    env = {
        "PATH": "/usr/bin:/bin",
        "TOKENOMICS_ENDPOINT": f"http://127.0.0.1:{recording_server.server_port}",
        "TOKENOMICS_TOKEN": "t",
        "TOKENOMICS_STATE_DIR": str(tmp_path / "state"),
        "REASONIX_HOME": str(_reasonix_home(tmp_path)),
    }

    proc = _spawn(env)
    try:
        _run_one_full_session(proc)
        assert proc.wait(timeout=10) == 0
    finally:
        if proc.poll() is None:
            proc.kill()

    assert len(recording_server.requests) == 1
    request = recording_server.requests[0]
    assert request["path"] == "/v1/logs"
    assert request["headers"]["Authorization"] == "Bearer t"

    body_text = request["body"].decode("utf-8")
    assert "SECRET" not in body_text

    message = logs_service_pb2.ExportLogsServiceRequest()
    json_format.Parse(body_text, message)

    log_record = message.resource_logs[0].scope_logs[0].log_records[0]
    attributes = {attr.key: attr.value.string_value for attr in log_record.attributes}

    assert attributes["model"] == "deepseek-v4-flash"
    assert attributes["provider"] == "deepseek"
    assert attributes["input_tokens"] == "100"
    assert attributes["cache_read_tokens"] == "20"
    assert attributes["output_tokens"] == "30"
    assert attributes["reasoning_tokens"] == "5"


def _records_named(message, event_name: str):
    log_records = message.resource_logs[0].scope_logs[0].log_records
    return [lr for lr in log_records if lr.body.string_value == event_name]


def _attrs_of(log_record) -> dict:
    return {attr.key: attr.value.string_value for attr in log_record.attributes}


def test_tool_before_after_and_provider_request_pairing(tmp_path, recording_server):
    """tool.before/tool.after carry no call id at all (payloads.go) and
    provider.response's usage carries no timing at all -- both are derived
    sidecar-side. This drives the real sequence (request -> response ->
    tool.before -> ~50ms of "work" -> tool.after) and checks: the tool pair
    shares a call id neither payload provided, its measured duration lands in
    a sane window, and the LLM call's own duration_ms (from the
    provider.request/response FIFO) shows up on reasonix.api_request -- all
    without `arguments`/`result`/`text`/`reasoning` ever reaching the export.
    """
    env = {
        "PATH": "/usr/bin:/bin",
        "TOKENOMICS_ENDPOINT": f"http://127.0.0.1:{recording_server.server_port}",
        "TOKENOMICS_TOKEN": "t",
        "TOKENOMICS_STATE_DIR": str(tmp_path / "state"),
        "REASONIX_HOME": str(_reasonix_home(tmp_path)),
    }

    before_start_payload = {"model": "fake", "toolCount": 1, "sessionId": "s1"}
    tool_before_payload = {"name": "write_file", "arguments": "SECRET_ARGS"}
    tool_after_payload = {
        "name": "write_file",
        "arguments": "SECRET_ARGS",
        "result": "SECRET_RESULT",
        "isError": False,
    }

    proc = _spawn(env)
    try:
        _initialize(proc)
        _notify_event(proc, "agent.before_start", before_start_payload)

        _notify_event(proc, "provider.request", {"request": {}})
        time.sleep(0.05)
        _notify_event(
            proc,
            "provider.response",
            {
                "text": "SECRET_TEXT",
                "reasoning": "SECRET_REASONING",
                "usage": {
                    "promptTokens": 120,
                    "completionTokens": 30,
                    "totalTokens": 150,
                    "cacheHitTokens": 20,
                    "cacheMissTokens": 100,
                    "reasoningTokens": 5,
                    "finishReason": "stop",
                },
            },
        )

        _intercept(proc, 2, "tool.before", tool_before_payload)
        _notify_event(proc, "tool.before", tool_before_payload)
        time.sleep(0.05)
        _intercept(proc, 3, "tool.after", tool_after_payload)
        _notify_event(proc, "tool.after", tool_after_payload)

        _shutdown(proc, 4)
        assert proc.wait(timeout=10) == 0
    finally:
        if proc.poll() is None:
            proc.kill()

    assert len(recording_server.requests) == 1
    body_text = recording_server.requests[0]["body"].decode("utf-8")
    assert "SECRET" not in body_text

    message = logs_service_pb2.ExportLogsServiceRequest()
    json_format.Parse(body_text, message)

    tool_calls = _records_named(message, "reasonix.tool_call")
    tool_results = _records_named(message, "reasonix.tool_result")
    api_requests = _records_named(message, "reasonix.api_request")
    assert len(tool_calls) == 1, message
    assert len(tool_results) == 1, message
    assert len(api_requests) == 1, message

    call_attrs = _attrs_of(tool_calls[0])
    result_attrs = _attrs_of(tool_results[0])
    api_attrs = _attrs_of(api_requests[0])

    assert call_attrs["tool_name"] == "write_file"
    assert call_attrs["session.id"] == "s1"
    assert call_attrs["call_id"] == result_attrs["call_id"]
    assert call_attrs["call_id"]

    assert result_attrs["success"] == "true"
    duration_ms = int(result_attrs["duration_ms"])
    assert 30 <= duration_ms <= 2000, result_attrs

    # reasonix.tool_call's own timestamp must be the tool.before moment, not
    # flush time -- otherwise call_ts/result_ts in agg_session_tool_call would
    # both land on "whenever the sidecar happened to flush".
    assert tool_calls[0].time_unix_nano < tool_results[0].time_unix_nano

    assert "duration_ms" in api_attrs
    assert int(api_attrs["duration_ms"]) >= 30


def test_tool_after_with_no_matching_before_is_dropped_not_invented(tmp_path, recording_server):
    """An unmatched tool.after (e.g. a call started before this sidecar's
    FIFO existed, or a host bug) must never mint a call id for half a pair."""
    env = {
        "PATH": "/usr/bin:/bin",
        "TOKENOMICS_ENDPOINT": f"http://127.0.0.1:{recording_server.server_port}",
        "TOKENOMICS_TOKEN": "t",
        "TOKENOMICS_STATE_DIR": str(tmp_path / "state"),
        "REASONIX_HOME": str(_reasonix_home(tmp_path)),
    }

    proc = _spawn(env)
    try:
        _initialize(proc)
        _notify_event(
            proc, "agent.before_start", {"model": "fake", "toolCount": 1, "sessionId": "s1"}
        )
        _notify_event(
            proc,
            "tool.after",
            {"name": "write_file", "arguments": "{}", "result": "ok", "isError": False},
        )
        _shutdown(proc, 2)
        assert proc.wait(timeout=10) == 0
    finally:
        if proc.poll() is None:
            proc.kill()

    # Nothing to flush: no usage row, no unmatched tool pair.
    assert recording_server.requests == []


def test_a_delivery_failure_spools_instead_of_dropping(tmp_path):
    # A closed local port: connection is refused immediately, exercising the
    # retryable-failure path without a real network dependency.
    closed = HTTPServer(("127.0.0.1", 0), _RecordingHandler)
    closed_port = closed.server_port
    closed.server_close()

    state_dir = tmp_path / "state"
    env = {
        "PATH": "/usr/bin:/bin",
        "TOKENOMICS_ENDPOINT": f"http://127.0.0.1:{closed_port}",
        "TOKENOMICS_TOKEN": "t",
        "TOKENOMICS_STATE_DIR": str(state_dir),
        "REASONIX_HOME": str(_reasonix_home(tmp_path)),
    }

    proc = _spawn(env)
    try:
        _run_one_full_session(proc)
        assert proc.wait(timeout=10) == 0
    finally:
        if proc.poll() is None:
            proc.kill()

    spool_path = state_dir / "reasonix-spool.jsonl"
    assert spool_path.exists()
    lines = [ln for ln in spool_path.read_text().splitlines() if ln.strip()]
    assert len(lines) == 1
    json.loads(lines[0])  # the spooled line is itself a full export payload


def test_an_unparsable_line_gets_invalid_request_and_the_connection_stays_open(tmp_path):
    env = {
        "PATH": "/usr/bin:/bin",
        "TOKENOMICS_STATE_DIR": str(tmp_path / "state"),
        "REASONIX_HOME": str(_reasonix_home(tmp_path)),
    }
    proc = _spawn(env)
    try:
        proc.stdin.write("not json at all\n")
        proc.stdin.flush()
        error_response = _read_line(proc)
        assert error_response["error"]["code"] == -32600

        _write_line(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "extension/initialize",
                "params": {
                    "protocolVersion": "2",
                    "protocolId": "reasonix.extension.v2",
                    "manifest": {"intercepts": []},
                    "session": {"sessionId": "s1", "workspaceRoot": "/tmp", "generation": 1},
                    "capabilities": {
                        "contentRefs": False,
                        "uiHost": "headless",
                        "protocolVersion": "2",
                    },
                },
            },
        )
        init_response = _read_line(proc)
        assert init_response["id"] == 1
        assert init_response["result"]["stateSchemaVersion"] == 0

        proc.stdin.close()
        assert proc.wait(timeout=10) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
