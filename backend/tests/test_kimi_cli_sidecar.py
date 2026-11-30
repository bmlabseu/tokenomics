"""The Kimi CLI usage sidecar: wire.jsonl parsing, model resolution, export.

Kimi CLI carries no token usage on its shell-hook payload at all -- only the
`wire.jsonl` transcript it already writes per session has it, in a
`StatusUpdate` message. These tests exercise the sidecar's read-from-disk
path directly (unlike Reasonix's stdio JSON-RPC sidecar, this one is a
one-shot script invoked per hook event, so there is no long-lived process to
drive) and, at the end, run it as a real subprocess once to prove the whole
thing -- stdin, config.toml, wire.jsonl, HTTP export -- works together, with
the exported body decoded through the real OTLP protobuf type.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from opentelemetry.proto.collector.logs.v1 import logs_service_pb2

SIDECAR_PATH = (
    Path(__file__).resolve().parents[2]
    / "agent"
    / "adapters"
    / "kimi-cli-tokenomics"
    / "bin"
    / "tokenomics-kimi-cli-sidecar.py"
)


def _load_sidecar():
    spec = importlib.util.spec_from_file_location("tokenomics_kimi_cli_sidecar", SIDECAR_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sidecar = _load_sidecar()

CONFIG_TOML = """\
default_model = "kimi-for-coding"

[providers.kimi-for-coding]
type = "kimi"
base_url = "https://api.kimi.com/coding/v1"
api_key = "sk-x"

[models.kimi-for-coding]
provider = "kimi-for-coding"
model = "kimi-for-coding"
max_context_size = 262144
"""


def _wire_line(
    *, ts: float, usage: dict | None, message_id: str = "msg-1", extra: dict | None = None
) -> str:
    payload = {"message_id": message_id, **(extra or {})}
    if usage is not None:
        payload["token_usage"] = usage
    return json.dumps({"timestamp": ts, "message": {"type": "StatusUpdate", "payload": payload}})


def test_wire_file_path_matches_kimi_clis_own_hash(monkeypatch, tmp_path):
    monkeypatch.setenv("KIMI_SHARE_DIR", str(tmp_path))
    cwd = "/work/some-project"
    digest = hashlib.md5(cwd.encode("utf-8")).hexdigest()  # noqa: S324 -- matching kimi-cli's own hash
    expected = tmp_path / "sessions" / digest / "sess-1" / "wire.jsonl"
    assert sidecar._wire_file_path(cwd, "sess-1") == expected


def test_resolve_model_and_provider_reads_default_model(monkeypatch, tmp_path):
    monkeypatch.setenv("KIMI_SHARE_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(CONFIG_TOML)

    model, provider = sidecar._resolve_model_and_provider()

    assert model == "kimi-for-coding"
    assert provider == "moonshot"  # provider type "kimi" normalised


def test_resolve_model_and_provider_never_raises_on_a_missing_config(monkeypatch, tmp_path):
    monkeypatch.setenv("KIMI_SHARE_DIR", str(tmp_path))

    model, provider = sidecar._resolve_model_and_provider()

    assert (model, provider) == ("", "")


def test_usage_events_skips_lines_with_no_token_usage():
    lines = [
        _wire_line(ts=1.0, usage=None),
        json.dumps({"type": "metadata", "protocol_version": "2"}),
        "",
        _wire_line(ts=2.0, usage={"input_other": 10, "output": 5}),
    ]

    events = sidecar._usage_events(lines)

    assert len(events) == 1
    assert events[0]["usage"] == {"input_other": 10, "output": 5}


def test_usage_events_never_reads_prompt_or_response_fields():
    line = _wire_line(
        ts=1.0,
        usage={"input_other": 10, "output": 5},
        extra={"trace_input": "SECRET_PROMPT", "trace_output": "SECRET_RESPONSE"},
    )

    events = sidecar._usage_events([line])

    blob = json.dumps(events)
    assert "SECRET_PROMPT" not in blob
    assert "SECRET_RESPONSE" not in blob


def test_new_lines_advances_the_offset_so_a_second_read_sees_nothing_new(monkeypatch, tmp_path):
    monkeypatch.setenv("TOKENOMICS_STATE_DIR", str(tmp_path / "state"))
    wire_path = tmp_path / "wire.jsonl"
    wire_path.write_text(_wire_line(ts=1.0, usage={"input_other": 1, "output": 1}) + "\n")

    first = sidecar._new_lines(wire_path, "sess-1")
    assert len(first) == 1

    second = sidecar._new_lines(wire_path, "sess-1")
    assert second == []

    wire_path.write_text(
        wire_path.read_text() + _wire_line(ts=2.0, usage={"input_other": 2, "output": 2}) + "\n"
    )
    third = sidecar._new_lines(wire_path, "sess-1")
    assert len(third) == 1


def test_log_record_renames_kosong_fields_to_canonical_names():
    event = {
        "ts": 1_700_000_000.0,
        "message_id": "msg-1",
        "usage": {
            "input_other": 100,
            "output": 20,
            "input_cache_read": 30,
            "input_cache_creation": 5,
        },
    }

    record = sidecar._log_record("sess-1", "kimi-for-coding", "moonshot", event)
    attrs = {kv["key"]: kv["value"]["stringValue"] for kv in record["attributes"]}

    assert attrs["input_tokens"] == "100"
    assert attrs["output_tokens"] == "20"
    assert attrs["cache_read_tokens"] == "30"
    assert attrs["cache_creation_tokens"] == "5"
    assert attrs["model"] == "kimi-for-coding"
    assert attrs["provider"] == "moonshot"
    assert record["body"]["stringValue"] == "kimi_cli.api_request"


def test_log_record_omits_zero_valued_token_fields():
    """A zero is not the same claim as "unknown"; kosong's own TokenUsage
    defaults cache fields to 0 when a provider never reports them, and
    writing that through as `cache_read_tokens="0"` would make an
    all-input-no-cache request look like a confirmed cache miss.
    """
    event = {
        "ts": 1.0,
        "message_id": "",
        "usage": {"input_other": 10, "output": 5, "input_cache_read": 0, "input_cache_creation": 0},
    }

    record = sidecar._log_record("sess-1", "m", "p", event)
    keys = {kv["key"] for kv in record["attributes"]}

    assert "cache_read_tokens" not in keys
    assert "cache_creation_tokens" not in keys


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


def test_main_reads_stdin_wire_jsonl_and_config_then_posts_real_otlp(tmp_path, recording_server):
    share_dir = tmp_path / "kimi-share"
    digest = hashlib.md5(str(tmp_path / "work").encode()).hexdigest()  # noqa: S324
    session_dir = share_dir / "sessions" / digest / "sess-1"
    session_dir.mkdir(parents=True)
    (session_dir / "wire.jsonl").write_text(
        _wire_line(ts=1.0, usage={"input_other": 10, "output": 5, "input_cache_read": 2}) + "\n"
    )
    (share_dir / "config.toml").write_text(CONFIG_TOML)

    payload = json.dumps({"session_id": "sess-1", "cwd": str(tmp_path / "work")})
    env = {
        "PATH": "/usr/bin:/bin",
        "KIMI_SHARE_DIR": str(share_dir),
        "TOKENOMICS_STATE_DIR": str(tmp_path / "tokenomics-state"),
        "TOKENOMICS_ENDPOINT": f"http://127.0.0.1:{recording_server.server_port}",
        "TOKENOMICS_TOKEN": "test-token",
    }

    result = subprocess.run(  # noqa: S603 -- fixed interpreter + fixed script path, no user input
        [sys.executable, str(SIDECAR_PATH)],
        input=payload,
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )

    assert result.returncode == 0, result.stderr
    assert len(recording_server.requests) == 1
    request = recording_server.requests[0]
    assert request["path"] == "/v1/logs"
    assert request["headers"]["Authorization"] == "Bearer test-token"

    export = logs_service_pb2.ExportLogsServiceRequest()
    from google.protobuf import json_format

    json_format.Parse(request["body"], export)
    records = [
        record for rl in export.resource_logs for sl in rl.scope_logs for record in sl.log_records
    ]
    assert len(records) == 1
    attrs = {kv.key: kv.value.string_value for kv in records[0].attributes}
    assert attrs["input_tokens"] == "10"
    assert attrs["output_tokens"] == "5"
    assert attrs["cache_read_tokens"] == "2"
    assert attrs["model"] == "kimi-for-coding"
    assert attrs["provider"] == "moonshot"


def test_main_never_fails_when_the_hook_payload_is_garbage():
    result = subprocess.run(  # noqa: S603
        [sys.executable, str(SIDECAR_PATH)],
        input="not json at all",
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin"},
        timeout=10,
    )

    assert result.returncode == 0
