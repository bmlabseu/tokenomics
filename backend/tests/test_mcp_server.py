"""`agent/mcp/tokenomics_mcp.py`: the stdio MCP server a coding agent registers to ask
Tokenomics "what has this repo cost" mid-session.

Drives the script exactly as a coding agent's MCP client would -- a subprocess
talking newline-delimited JSON-RPC over stdin/stdout -- against a small stdlib
`HTTPServer` standing in for Tokenomics's own API. No Django, no database: the script
is a standalone stdlib client of an HTTP API, and the questions here are about
the wire protocol and the pseudonymisation it applies, not about
`analytics.queries` (already exercised in `test_analytics_clickhouse.py` and
`test_role_sweep.py`) or `ReadApiKeyAuthentication` (`test_read_api_keys.py`).
This is why the module needs neither `DATABASE_URL`/`REDIS_URL` nor
`TOKENOMICS_TESTS_NO_CLICKHOUSE` -- it never imports Django settings at all.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

SERVER = Path(__file__).resolve().parents[2] / "agent" / "mcp" / "tokenomics_mcp.py"

READ_KEY = "al_read_testkey"


class _FakeAgen(BaseHTTPRequestHandler):
    """Stands in for Tokenomics's `/api/v1/orgs/<slug>/...` surface.

    Records every request it receives (`server.requests`) so tests can assert on
    the path, query string and `Authorization` header the script actually sent,
    and serves canned bodies keyed on `server.responses[path]` so each test can
    shape exactly the envelope it wants to see redacted (or not).
    """

    def do_GET(self):
        self.server.requests.append(
            {
                "path": self.path,
                "authorization": self.headers.get("Authorization", ""),
            }
        )
        path_only = self.path.split("?", 1)[0]

        if self.headers.get("Authorization") != f"Bearer {READ_KEY}":
            self._respond(401, {"detail": "Invalid API key"})
            return

        canned = self.server.responses.get(path_only)
        if canned is None:
            self._respond(404, {"detail": "not found"})
            return
        self._respond(200, canned)

    def _respond(self, status: int, body: dict) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt, *args):  # silence default stderr access logging
        pass


@pytest.fixture
def fake_tokenomics():
    server = HTTPServer(("127.0.0.1", 0), _FakeAgen)
    server.requests = []
    server.responses = {}
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join(timeout=5)


@pytest.fixture
def env(fake_tokenomics, tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENOMICS_READ_KEY", READ_KEY)
    monkeypatch.setenv("TOKENOMICS_ENDPOINT", f"http://127.0.0.1:{fake_tokenomics.server_port}")
    monkeypatch.setenv("TOKENOMICS_ORG", "acme")
    monkeypatch.setenv("TOKENOMICS_STATE_DIR", str(tmp_path / "state"))
    import os

    return os.environ.copy()


class _Client:
    """One live `tokenomics_mcp.py` subprocess, with helpers to speak newline-delimited
    JSON-RPC to it the way a real MCP client would."""

    def __init__(self, proc: subprocess.Popen):
        self.proc = proc
        self._next_id = 1

    def send(self, message: dict) -> None:
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def send_raw(self, line: str) -> None:
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()

    def recv(self, timeout: float = 5.0) -> dict:
        import time

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            line = self.proc.stdout.readline()
            if line:
                return json.loads(line)
        raise TimeoutError("tokenomics_mcp.py did not respond in time")

    def request(self, method: str, params: dict | None = None) -> dict:
        msg_id = self._next_id
        self._next_id += 1
        self.send({"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params or {}})
        response = self.recv()
        assert response["id"] == msg_id
        return response

    def call_tool(self, name: str, arguments: dict | None = None) -> dict:
        response = self.request("tools/call", {"name": name, "arguments": arguments or {}})
        assert "result" in response, response
        return response["result"]

    def tool_json(self, name: str, arguments: dict | None = None) -> dict:
        result = self.call_tool(name, arguments)
        assert not result.get("isError"), result
        return json.loads(result["content"][0]["text"])


@pytest.fixture
def client(env):
    proc = subprocess.Popen(  # noqa: S603 -- fixed local script path, not untrusted input
        [sys.executable, str(SERVER)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        text=True,
        bufsize=1,
    )
    try:
        yield _Client(proc)
    finally:
        if proc.poll() is None:
            proc.stdin.close()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


def _initialize(client: _Client) -> dict:
    response = client.request(
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "0"},
        },
    )
    client.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    return response


# ---------------------------------------------------------------------------
# Handshake and discovery
# ---------------------------------------------------------------------------


def test_initialize_declares_protocol_version_and_tool_capability(client):
    response = _initialize(client)

    result = response["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert "tools" in result["capabilities"]
    assert result["serverInfo"]["name"] == "tokenomics"


def test_notifications_initialized_gets_no_response(client):
    """A notification (no `id`) must produce no reply on the wire -- the very
    next thing read back must be the response to a request sent afterwards,
    not some stray answer to the notification."""
    _initialize(client)

    probe = client.request("tools/list")
    assert "tools" in probe["result"]


def test_tools_list_exposes_get_usage_and_get_recommendations(client):
    _initialize(client)

    response = client.request("tools/list")

    names = {tool["name"] for tool in response["result"]["tools"]}
    assert names == {"get_usage", "get_recommendations"}
    get_usage = next(t for t in response["result"]["tools"] if t["name"] == "get_usage")
    assert get_usage["inputSchema"]["properties"]["group_by"]["enum"] == [
        "model",
        "repo",
        "developer",
    ]


# ---------------------------------------------------------------------------
# get_usage
# ---------------------------------------------------------------------------


def test_get_usage_happy_path_hits_overview_with_bearer_auth(client, fake_tokenomics):
    fake_tokenomics.responses["/api/v1/orgs/acme/overview"] = {
        "coverage": {"exact": 10, "total": 12},
        "spend": {
            "value": 500000,
            "unit": "usd_micros",
            "attribution": {},
            "estimated": True,
            "suppressed": False,
        },
        "tokens": {},
        "teams": [],
    }
    _initialize(client)

    data = client.tool_json("get_usage", {})

    assert data["coverage"]["exact"] == 10
    [request] = fake_tokenomics.requests
    assert request["path"] == "/api/v1/orgs/acme/overview"
    assert request["authorization"] == f"Bearer {READ_KEY}"


def test_get_usage_group_by_model_calls_cost_over_time(client, fake_tokenomics):
    fake_tokenomics.responses["/api/v1/orgs/acme/cost-over-time"] = {
        "granularity": "day",
        "group_by": "model",
        "unit": "usd_micros",
        "estimated": True,
        "series": ["claude-opus"],
        "buckets": [],
    }
    _initialize(client)

    data = client.tool_json(
        "get_usage", {"group_by": "model", "start": "2026-08-01", "end": "2026-08-27"}
    )

    assert data["group_by"] == "model"
    [request] = fake_tokenomics.requests
    assert request["path"].startswith("/api/v1/orgs/acme/cost-over-time?")
    assert "group_by=model" in request["path"]
    assert "start=2026-08-01" in request["path"]
    assert "end=2026-08-27" in request["path"]


def test_get_usage_group_by_repo_calls_repositories(client, fake_tokenomics):
    fake_tokenomics.responses["/api/v1/orgs/acme/repositories"] = {"results": []}
    _initialize(client)

    client.tool_json("get_usage", {"group_by": "repo"})

    [request] = fake_tokenomics.requests
    assert request["path"].startswith("/api/v1/orgs/acme/repositories")


def test_get_usage_rejects_an_unsupported_group_by_without_calling_tokenomics(
    client, fake_tokenomics
):
    _initialize(client)

    result = client.call_tool("get_usage", {"group_by": "team"})

    assert result["isError"] is True
    assert "group_by" in result["content"][0]["text"]
    assert fake_tokenomics.requests == []


# ---------------------------------------------------------------------------
# Pseudonymisation
# ---------------------------------------------------------------------------


def _developer_row_response():
    return {
        "granularity": "individual",
        "results": [
            {
                "developer_id": "42",
                "user_email": "vic@acme.example",
                "avatar_url": "https://avatars.example/vic.png",
                "team_id": "t1",
                "sessions": 3,
                "requests": 10,
                "cost": {
                    "value": 1000,
                    "unit": "usd_micros",
                    "attribution": {},
                    "estimated": True,
                    "suppressed": False,
                },
                "input_tokens": {
                    "value": 100,
                    "unit": "tokens",
                    "attribution": {},
                    "estimated": False,
                    "suppressed": False,
                },
                "output_tokens": {
                    "value": 50,
                    "unit": "tokens",
                    "attribution": {},
                    "estimated": False,
                    "suppressed": False,
                },
                "cache_read_tokens": {
                    "value": 0,
                    "unit": "tokens",
                    "attribution": {},
                    "estimated": False,
                    "suppressed": False,
                },
            }
        ],
        "suppressed": False,
        "withheld": 0,
    }


def test_developer_identity_is_pseudonymised_by_default(client, fake_tokenomics):
    fake_tokenomics.responses["/api/v1/orgs/acme/developers"] = _developer_row_response()
    _initialize(client)

    data = client.tool_json("get_usage", {"group_by": "developer"})

    row = data["results"][0]
    assert row["user_email"] != "vic@acme.example"
    assert row["developer_id"] != "42"
    assert row["user_email"] == row["developer_id"]  # one pseudonym per identity
    assert row["user_email"].startswith("dev-")
    assert len(row["user_email"]) == len("dev-") + 6
    assert row["avatar_url"] == ""
    # Everything not identity-shaped survives untouched -- the envelope is the
    # honesty layer (CLAUDE.md invariant 6) and redaction must not strip it.
    assert row["cost"] == {
        "value": 1000,
        "unit": "usd_micros",
        "attribution": {},
        "estimated": True,
        "suppressed": False,
    }
    assert data["withheld"] == 0


def test_include_identities_disables_pseudonymisation(client, fake_tokenomics):
    fake_tokenomics.responses["/api/v1/orgs/acme/developers"] = _developer_row_response()
    _initialize(client)

    data = client.tool_json("get_usage", {"group_by": "developer", "include_identities": True})

    row = data["results"][0]
    assert row["user_email"] == "vic@acme.example"
    assert row["developer_id"] == "42"
    assert row["avatar_url"] == "https://avatars.example/vic.png"


def test_pseudonym_is_stable_across_two_calls_in_one_session(client, fake_tokenomics):
    fake_tokenomics.responses["/api/v1/orgs/acme/developers"] = _developer_row_response()
    _initialize(client)

    first = client.tool_json("get_usage", {"group_by": "developer"})
    second = client.tool_json("get_usage", {"group_by": "developer"})

    assert first["results"][0]["user_email"] == second["results"][0]["user_email"]


def test_repo_names_are_never_pseudonymised(client, fake_tokenomics):
    """The deliberate divergence from CodeBurn: repos stay real because an agent
    asking about its own repository needs the real name back."""
    fake_tokenomics.responses["/api/v1/orgs/acme/repositories"] = {
        "results": [
            {
                "repo_key": "github.com/acme/widgets",
                "developers": [
                    {
                        "developer_id": "42",
                        "user_email": "vic@acme.example",
                        "avatar_url": "",
                    }
                ],
                "developer_count": 1,
                "sessions": 1,
                "requests": 1,
                "pull_requests": 0,
                "models": ["claude-opus"],
                "cost": {
                    "value": 1,
                    "unit": "usd_micros",
                    "attribution": {},
                    "estimated": True,
                    "suppressed": False,
                },
                "input_tokens": {
                    "value": 1,
                    "unit": "tokens",
                    "attribution": {},
                    "estimated": False,
                    "suppressed": False,
                },
                "output_tokens": {
                    "value": 1,
                    "unit": "tokens",
                    "attribution": {},
                    "estimated": False,
                    "suppressed": False,
                },
                "cache_read_tokens": {
                    "value": 0,
                    "unit": "tokens",
                    "attribution": {},
                    "estimated": False,
                    "suppressed": False,
                },
            }
        ]
    }
    _initialize(client)

    data = client.tool_json("get_usage", {"group_by": "repo"})

    row = data["results"][0]
    assert row["repo_key"] == "github.com/acme/widgets"  # untouched
    assert row["developers"][0]["user_email"] != "vic@acme.example"  # redacted


# ---------------------------------------------------------------------------
# get_recommendations
# ---------------------------------------------------------------------------


def test_get_recommendations_hits_the_trailing_slash_path(client, fake_tokenomics):
    fake_tokenomics.responses["/api/v1/orgs/acme/recommendations/"] = {
        "summary": {"measured": 1, "estimated": 2},
        "recommendations": [
            {
                "id": 7,
                "kind": "model_routing",
                "subject_kind": "repo",
                "subject_key": "github.com/acme/widgets",
                "window_start": "2026-08-01",
                "window_end": "2026-08-27",
                "basis": "estimated",
                "estimated_savings": {
                    "value": 42000,
                    "unit": "usd_micros",
                    "attribution": {},
                    "estimated": True,
                    "suppressed": False,
                },
                "evidence": {},
                "status": "open",
                "verdict": None,
                "realized_savings": None,
                "measured_at": None,
                "created_at": "2026-08-20T00:00:00Z",
            }
        ],
    }
    _initialize(client)

    data = client.tool_json("get_recommendations", {})

    assert data["summary"] == {"measured": 1, "estimated": 2}
    assert data["recommendations"][0]["subject_key"] == "github.com/acme/widgets"
    [request] = fake_tokenomics.requests
    assert request["path"] == "/api/v1/orgs/acme/recommendations/"


# ---------------------------------------------------------------------------
# Error handling -- must never crash the process
# ---------------------------------------------------------------------------


def test_malformed_frame_is_survived_and_logged_not_crashed(client):
    """A stray non-JSON line on stdin must not desync or kill the process --
    the very next well-formed request must still get a normal answer."""
    client.send_raw("this is not json at all {{{")
    parse_error = client.recv()
    assert parse_error["error"]["code"] == -32700
    assert parse_error["id"] is None

    response = client.request("tools/list")
    assert "tools" in response["result"]

    assert client.proc.poll() is None  # still alive


def test_unknown_method_gets_minus_32601(client):
    response = client.request("prompts/list")

    assert response["error"]["code"] == -32601


def test_api_401_becomes_a_clean_tool_error_not_a_crash(client, fake_tokenomics, monkeypatch):
    # The fixture's fake server rejects anything but the configured key -- send
    # a request that will be authenticated with a key the fake server does not
    # recognise, by pointing the client at a *different* env-configured key
    # than the server accepts. Simplest way: leave TOKENOMICS_READ_KEY as configured
    # by the `env` fixture (which the server *does* accept) and instead ask the
    # fake server to reject everything for this one test.
    fake_tokenomics.responses.clear()  # any path 404s if reached, but auth is checked first

    def reject_everyone(self):
        self.send_response(401)
        self.send_header("Content-Type", "application/json")
        body = b'{"detail": "Invalid API key"}'
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    monkeypatch.setattr(_FakeAgen, "do_GET", reject_everyone)
    _initialize(client)

    result = client.call_tool("get_usage", {})

    assert result["isError"] is True
    assert "401" in result["content"][0]["text"]
    assert client.proc.poll() is None


def test_missing_env_vars_is_a_clean_tool_error(fake_tokenomics, monkeypatch, tmp_path):
    """No TOKENOMICS_READ_KEY/TOKENOMICS_ENDPOINT/TOKENOMICS_ORG at all -- e.g. a client that
    launched the server before finishing its own config UI. `tools/list` must
    still work (discovery does not need credentials); only an actual call does."""
    import os

    bare_env = {"PATH": os.environ.get("PATH", "")}
    proc = subprocess.Popen(  # noqa: S603 -- fixed local script path, not untrusted input
        [sys.executable, str(SERVER)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=bare_env,
        text=True,
        bufsize=1,
    )
    try:
        bare_client = _Client(proc)
        _initialize(bare_client)

        listed = bare_client.request("tools/list")
        assert "tools" in listed["result"]

        result = bare_client.call_tool("get_usage", {})
        assert result["isError"] is True
        assert "TOKENOMICS_READ_KEY" in result["content"][0]["text"]
    finally:
        proc.stdin.close()
        proc.wait(timeout=5)


def test_exits_zero_on_stdin_eof(client):
    _initialize(client)
    client.request("tools/list")

    client.proc.stdin.close()
    return_code = client.proc.wait(timeout=5)

    assert return_code == 0
