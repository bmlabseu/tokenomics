"""agent/readers/quota_probe.py.

No Django, no database: the probe is a standalone stdlib script imported by
path, the same way test_reader_cursor.py loads local_usage.py. Each provider
gets a throwaway local HTTP server standing in for the vendor's real
endpoint (never the real host -- every *_QUOTA_ENDPOINT constant is
overridable for exactly this reason) and a fixture credential file, and each
gets the four states the probe promises in `--status`: ok, 401-then-reread,
unreachable (a bounded timeout), and shape-changed (a 200 the probe cannot
parse). The one assertion that runs across every scenario is the one the
whole feature exists to satisfy: the literal credential value must never
appear in a record, a spool entry, or anything printed to stdout.
"""

from __future__ import annotations

import http.server
import importlib.util
import json
import threading
import time
from pathlib import Path

import pytest

READER_PATH = Path(__file__).resolve().parents[2] / "agent" / "readers" / "quota_probe.py"


def _load_reader():
    spec = importlib.util.spec_from_file_location("tokenomics_quota_probe", READER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


reader = _load_reader()


class _FakeVendorServer:
    """One throwaway HTTP server, routing by the tail of the request path so
    Gemini's two-step `:loadCodeAssist` / `:retrieveUserQuota` calls each get
    their own scripted response.

    `routes` maps a path key to a list of `(status, body)` pairs, consumed in
    order; a route with only one entry repeats it forever, which is what
    lets a 401-then-retry test reuse the same server for both calls.
    """

    def __init__(self, routes: dict[str, list[tuple[int, object]]], *, delay: float = 0):
        self.routes = routes
        self.delay = delay
        self.headers_seen: list[dict] = []
        handler = self._handler()
        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def _handler(self):
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _respond(self):
                if outer.delay:
                    time.sleep(outer.delay)
                outer.headers_seen.append(dict(self.headers))
                path = self.path
                key = path.rsplit(":", 1)[-1] if ":" in path else path
                queue = outer.routes.get(key) or outer.routes.get("*")
                if not queue:
                    self.send_response(404)
                    self.end_headers()
                    return
                status, body = queue.pop(0) if len(queue) > 1 else queue[0]
                payload = body if isinstance(body, bytes | bytearray) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                self._respond()

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                self.rfile.read(length)
                self._respond()

            def log_message(self, *args):
                pass

        return Handler

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_port}"

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)


@pytest.fixture
def fake_server():
    servers: list[_FakeVendorServer] = []

    def _make(routes: dict, *, delay: float = 0) -> _FakeVendorServer:
        server = _FakeVendorServer(routes, delay=delay)
        servers.append(server)
        return server

    yield _make
    for server in servers:
        server.close()


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.setattr(reader, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(reader, "SPOOL_PATH", tmp_path / "state" / "quota-spool.jsonl")
    # A bounded, short timeout so the "unreachable" scenario's server-side
    # delay does not slow the suite down while still genuinely exceeding it.
    monkeypatch.setattr(reader, "REQUEST_TIMEOUT_S", 0.3)
    # This test machine may have a real Claude Code login in its actual
    # macOS Keychain. Without this, a test whose credential *file* is
    # missing falls through to that real Keychain item and would make a
    # real request, with a real token, to api.anthropic.com -- exactly the
    # kind of accidental production traffic a test suite must never risk.
    # Neutered here, once, for every test; a test that wants to exercise the
    # Keychain path overrides `reader._security_find_generic_password`
    # itself with its own fake.
    monkeypatch.setattr(
        reader, "_security_find_generic_password", lambda service, account: ("not_found", None)
    )
    yield


# ---------------------------------------------------------------------------
# Claude
# ---------------------------------------------------------------------------


def _write_claude_credential(path: Path, token: str) -> None:
    path.write_text(json.dumps({"claudeAiOauth": {"accessToken": token, "rateLimitTier": "pro"}}))


def test_claude_ok(tmp_path, monkeypatch, fake_server):
    cred_path = tmp_path / "claude_credentials.json"
    _write_claude_credential(cred_path, "sk-ant-oat-CLAUDE-SECRET-1")
    monkeypatch.setattr(reader, "CLAUDE_CREDENTIAL_PATH", cred_path)

    server = fake_server(
        {
            "/api/oauth/usage": [
                (
                    200,
                    {
                        "five_hour": {"utilization": 42.0, "resets_at": "2026-09-02T18:00:00Z"},
                        "seven_day": {"utilization": 10.0, "resets_at": "2026-09-08T00:00:00Z"},
                    },
                )
            ]
        }
    )
    monkeypatch.setattr(reader, "CLAUDE_ENDPOINT", server.url + "/api/oauth/usage")

    outcome = reader.probe_claude()

    assert outcome["status"] == "ok"
    kinds = {r["window_kind"] for r in outcome["records"]}
    assert kinds == {"five_hour", "weekly"}
    five_hour = next(r for r in outcome["records"] if r["window_kind"] == "five_hour")
    assert five_hour["used"] == 42.0
    assert five_hour["limit"] == 100.0
    assert five_hour["source"] == "live"
    # The Authorization header the fake server actually received carries the
    # real token -- that is authentication working as intended.
    assert any("SECRET" in h.get("Authorization", "") for h in server.headers_seen)


def test_claude_401_then_reread_succeeds(tmp_path, monkeypatch, fake_server):
    cred_path = tmp_path / "claude_credentials.json"
    _write_claude_credential(cred_path, "sk-ant-oat-STALE-TOKEN")
    monkeypatch.setattr(reader, "CLAUDE_CREDENTIAL_PATH", cred_path)

    server = fake_server(
        {
            "/api/oauth/usage": [
                (401, {"error": "invalid token"}),
                (200, {"five_hour": {"utilization": 5.0, "resets_at": None}}),
            ]
        }
    )
    monkeypatch.setattr(reader, "CLAUDE_ENDPOINT", server.url + "/api/oauth/usage")

    # Simulate Claude Code's own login flow rotating the file mid-probe, the
    # same way a real 401 would coincide with a background refresh.
    original_fetch = reader._claude_credential

    def _reread_with_rotation():
        _write_claude_credential(cred_path, "sk-ant-oat-ROTATED-TOKEN")
        return original_fetch()

    calls = {"n": 0}

    def _credential_side_effect():
        calls["n"] += 1
        if calls["n"] == 1:
            return original_fetch()
        return _reread_with_rotation()

    monkeypatch.setattr(reader, "_claude_credential", _credential_side_effect)

    outcome = reader.probe_claude()

    assert outcome["status"] == "ok"
    assert len(outcome["records"]) == 1
    # Never call a refresh endpoint: only two GETs happened, both against the
    # usage endpoint itself.
    assert len(server.headers_seen) == 2


def test_claude_unreachable_on_timeout(tmp_path, monkeypatch, fake_server):
    cred_path = tmp_path / "claude_credentials.json"
    _write_claude_credential(cred_path, "sk-ant-oat-SECRET-2")
    monkeypatch.setattr(reader, "CLAUDE_CREDENTIAL_PATH", cred_path)

    server = fake_server({"/api/oauth/usage": [(200, {})]}, delay=2.0)
    monkeypatch.setattr(reader, "CLAUDE_ENDPOINT", server.url + "/api/oauth/usage")

    outcome = reader.probe_claude()

    assert outcome["status"] == "unreachable"
    assert outcome["records"] == []


def test_claude_shape_changed(tmp_path, monkeypatch, fake_server):
    cred_path = tmp_path / "claude_credentials.json"
    _write_claude_credential(cred_path, "sk-ant-oat-SECRET-3")
    monkeypatch.setattr(reader, "CLAUDE_CREDENTIAL_PATH", cred_path)

    server = fake_server({"/api/oauth/usage": [(200, {"some_new_field": True})]})
    monkeypatch.setattr(reader, "CLAUDE_ENDPOINT", server.url + "/api/oauth/usage")

    outcome = reader.probe_claude()

    assert outcome["status"] == "shape-changed"
    assert outcome["records"] == []


def test_claude_missing_credential_is_unreachable(tmp_path, monkeypatch):
    monkeypatch.setattr(reader, "CLAUDE_CREDENTIAL_PATH", tmp_path / "does-not-exist.json")
    outcome = reader.probe_claude()
    assert outcome["status"] == "unreachable"


# ---------------------------------------------------------------------------
# Codex
# ---------------------------------------------------------------------------


def _write_codex_auth(path: Path, token: str, *, auth_mode: str = "chatgpt") -> None:
    path.write_text(
        json.dumps({"auth_mode": auth_mode, "tokens": {"access_token": token, "account_id": "a1"}})
    )


def test_codex_ok_with_credits_window(tmp_path, monkeypatch, fake_server):
    cred_path = tmp_path / "auth.json"
    _write_codex_auth(cred_path, "codex-SECRET-1")
    monkeypatch.setattr(reader, "CODEX_AUTH_PATH", cred_path)

    server = fake_server(
        {
            "/usage": [
                (
                    200,
                    {
                        "rate_limit": {
                            "primary_window": {"used_percent": 12.0, "limit_window_seconds": 18000},
                        },
                        "spend_control": {"limit": 100.0, "used": 30.0},
                    },
                )
            ]
        }
    )
    monkeypatch.setattr(reader, "CODEX_ENDPOINT", server.url + "/usage")

    outcome = reader.probe_codex()

    assert outcome["status"] == "ok"
    by_kind = {r["window_kind"]: r for r in outcome["records"]}
    assert by_kind["five_hour"]["used"] == 12.0
    assert by_kind["credits"]["used"] == 30.0
    assert by_kind["credits"]["limit"] == 100.0


def test_codex_401_then_reread_never_calls_refresh_endpoint(tmp_path, monkeypatch, fake_server):
    cred_path = tmp_path / "auth.json"
    _write_codex_auth(cred_path, "codex-STALE")
    monkeypatch.setattr(reader, "CODEX_AUTH_PATH", cred_path)

    server = fake_server(
        {
            "/usage": [
                (401, {"error": "expired"}),
                (200, {"rate_limit": {"primary_window": {"used_percent": 1.0}}}),
            ]
        }
    )
    monkeypatch.setattr(reader, "CODEX_ENDPOINT", server.url + "/usage")

    calls = {"n": 0}
    original = reader._codex_auth

    def _side_effect():
        calls["n"] += 1
        if calls["n"] == 1:
            return original()
        _write_codex_auth(cred_path, "codex-ROTATED")
        return original()

    monkeypatch.setattr(reader, "_codex_auth", _side_effect)

    outcome = reader.probe_codex()

    assert outcome["status"] == "ok"
    # Exactly the usage endpoint, twice -- never auth.openai.com/oauth/token.
    assert len(server.headers_seen) == 2


def test_codex_unauthorized_when_reread_does_not_change(tmp_path, monkeypatch, fake_server):
    cred_path = tmp_path / "auth.json"
    _write_codex_auth(cred_path, "codex-SAME-TOKEN")
    monkeypatch.setattr(reader, "CODEX_AUTH_PATH", cred_path)

    server = fake_server({"/usage": [(401, {})]})
    monkeypatch.setattr(reader, "CODEX_ENDPOINT", server.url + "/usage")

    outcome = reader.probe_codex()

    assert outcome["status"] == "unauthorized"
    assert outcome["records"] == []


def test_codex_wrong_auth_mode_is_unreachable(tmp_path, monkeypatch):
    cred_path = tmp_path / "auth.json"
    _write_codex_auth(cred_path, "codex-API-KEY", auth_mode="apikey")
    monkeypatch.setattr(reader, "CODEX_AUTH_PATH", cred_path)

    outcome = reader.probe_codex()
    assert outcome["status"] == "unreachable"


# ---------------------------------------------------------------------------
# Copilot
# ---------------------------------------------------------------------------


def _write_copilot_hosts(path: Path, token: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"github.com": {"oauth_token": token}}))


def test_copilot_ok(tmp_path, monkeypatch, fake_server):
    hosts_path = tmp_path / "hosts.json"
    _write_copilot_hosts(hosts_path, "gho_SECRET-COPILOT-1")
    monkeypatch.setattr(reader, "COPILOT_HOSTS_PATH", hosts_path)
    monkeypatch.setattr(reader, "COPILOT_APPS_PATH", tmp_path / "apps-missing.json")

    server = fake_server(
        {
            "/user": [
                (
                    200,
                    {
                        "quota_snapshots": {
                            "premium_interactions": {"percent_remaining": 70.0, "entitlement": 300}
                        }
                    },
                )
            ]
        }
    )
    monkeypatch.setattr(reader, "COPILOT_ENDPOINT", server.url + "/user")

    outcome = reader.probe_copilot()

    assert outcome["status"] == "ok"
    assert len(outcome["records"]) == 1
    assert outcome["records"][0]["window_kind"] == "monthly"
    assert outcome["records"][0]["used"] == 30.0


def test_copilot_401_then_reread(tmp_path, monkeypatch, fake_server):
    hosts_path = tmp_path / "hosts.json"
    _write_copilot_hosts(hosts_path, "gho_STALE")
    monkeypatch.setattr(reader, "COPILOT_HOSTS_PATH", hosts_path)
    monkeypatch.setattr(reader, "COPILOT_APPS_PATH", tmp_path / "apps-missing.json")

    server = fake_server(
        {
            "/user": [
                (401, {}),
                (
                    200,
                    {
                        "quota_snapshots": {
                            "premium_interactions": {"percent_remaining": 100.0, "entitlement": 300}
                        }
                    },
                ),
            ]
        }
    )
    monkeypatch.setattr(reader, "COPILOT_ENDPOINT", server.url + "/user")

    calls = {"n": 0}

    def _side_effect():
        calls["n"] += 1
        if calls["n"] == 1:
            return "gho_STALE"
        _write_copilot_hosts(hosts_path, "gho_ROTATED")
        return "gho_ROTATED"

    monkeypatch.setattr(reader, "_copilot_credential", _side_effect)

    outcome = reader.probe_copilot()

    assert outcome["status"] == "ok"


def test_copilot_shape_changed(tmp_path, monkeypatch, fake_server):
    hosts_path = tmp_path / "hosts.json"
    _write_copilot_hosts(hosts_path, "gho_SECRET-2")
    monkeypatch.setattr(reader, "COPILOT_HOSTS_PATH", hosts_path)
    monkeypatch.setattr(reader, "COPILOT_APPS_PATH", tmp_path / "apps-missing.json")

    server = fake_server({"/user": [(200, {"unexpected": True})]})
    monkeypatch.setattr(reader, "COPILOT_ENDPOINT", server.url + "/user")

    outcome = reader.probe_copilot()
    assert outcome["status"] == "shape-changed"


# ---------------------------------------------------------------------------
# Gemini CLI (two-step: loadCodeAssist, then retrieveUserQuota)
# ---------------------------------------------------------------------------


def _write_gemini_credential(path: Path, token: str) -> None:
    path.write_text(json.dumps({"access_token": token}))


def test_gemini_ok(tmp_path, monkeypatch, fake_server):
    cred_path = tmp_path / "oauth_creds.json"
    _write_gemini_credential(cred_path, "ya29.SECRET-GEMINI-1")
    monkeypatch.setattr(reader, "GEMINI_CREDENTIAL_PATH", cred_path)

    server = fake_server(
        {
            "loadCodeAssist": [(200, {"cloudaicompanionProject": "proj-1"})],
            "retrieveUserQuota": [
                (
                    200,
                    {
                        "buckets": [
                            {"modelId": "gemini-pro", "remainingFraction": 0.8},
                            {"modelId": "gemini-flash", "remainingFraction": 0.5},
                        ]
                    },
                )
            ],
        }
    )
    monkeypatch.setattr(reader, "GEMINI_ENDPOINT", server.url + "/v1internal")

    outcome = reader.probe_gemini()

    assert outcome["status"] == "ok"
    assert len(outcome["records"]) == 1
    # The tighter bucket (50% remaining -> 50% used) wins.
    assert outcome["records"][0]["used"] == 50.0


def test_gemini_unauthorized(tmp_path, monkeypatch, fake_server):
    cred_path = tmp_path / "oauth_creds.json"
    _write_gemini_credential(cred_path, "ya29.SAME-TOKEN")
    monkeypatch.setattr(reader, "GEMINI_CREDENTIAL_PATH", cred_path)

    server = fake_server({"loadCodeAssist": [(401, {})]})
    monkeypatch.setattr(reader, "GEMINI_ENDPOINT", server.url + "/v1internal")

    outcome = reader.probe_gemini()
    assert outcome["status"] == "unauthorized"


def test_gemini_unreachable_on_timeout(tmp_path, monkeypatch, fake_server):
    cred_path = tmp_path / "oauth_creds.json"
    _write_gemini_credential(cred_path, "ya29.SECRET-2")
    monkeypatch.setattr(reader, "GEMINI_CREDENTIAL_PATH", cred_path)

    server = fake_server({"loadCodeAssist": [(200, {})]}, delay=2.0)
    monkeypatch.setattr(reader, "GEMINI_ENDPOINT", server.url + "/v1internal")

    outcome = reader.probe_gemini()
    assert outcome["status"] == "unreachable"


# ---------------------------------------------------------------------------
# Kimi CLI
# ---------------------------------------------------------------------------


def _write_kimi_credential(path: Path, token: str, *, expires_in: float = 3600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"access_token": token, "expires_at": reader.now_epoch() + expires_in})
    )


def test_kimi_ok(tmp_path, monkeypatch, fake_server):
    cred_path = tmp_path / "kimi-code.json"
    _write_kimi_credential(cred_path, "kimi-SECRET-1")
    monkeypatch.setattr(reader, "KIMI_CREDENTIAL_PATH", cred_path)

    server = fake_server(
        {
            "/coding/v1/usages": [
                (200, {"usage": {"limit": 500, "used": 120}, "limits": []}),
            ]
        }
    )
    monkeypatch.setattr(reader, "KIMI_ENDPOINT", server.url + "/coding/v1/usages")

    outcome = reader.probe_kimi()

    assert outcome["status"] == "ok"
    assert outcome["records"][0]["window_kind"] == "weekly"
    assert outcome["records"][0]["used"] == 120.0
    assert outcome["records"][0]["limit"] == 500.0


def test_kimi_401_is_terminal_never_refreshed(tmp_path, monkeypatch, fake_server):
    cred_path = tmp_path / "kimi-code.json"
    _write_kimi_credential(cred_path, "kimi-SECRET-2")
    monkeypatch.setattr(reader, "KIMI_CREDENTIAL_PATH", cred_path)

    server = fake_server({"/coding/v1/usages": [(401, {})]})
    monkeypatch.setattr(reader, "KIMI_ENDPOINT", server.url + "/coding/v1/usages")

    outcome = reader.probe_kimi()

    assert outcome["status"] == "unauthorized"
    # Exactly one call: no retry, no refresh attempt.
    assert len(server.headers_seen) == 1


def test_kimi_expired_token_is_unreachable_without_a_network_call(tmp_path, monkeypatch):
    cred_path = tmp_path / "kimi-code.json"
    _write_kimi_credential(cred_path, "kimi-SECRET-3", expires_in=-10)
    monkeypatch.setattr(reader, "KIMI_CREDENTIAL_PATH", cred_path)

    outcome = reader.probe_kimi()
    assert outcome["status"] == "unreachable"


def test_kimi_shape_changed(tmp_path, monkeypatch, fake_server):
    cred_path = tmp_path / "kimi-code.json"
    _write_kimi_credential(cred_path, "kimi-SECRET-4")
    monkeypatch.setattr(reader, "KIMI_CREDENTIAL_PATH", cred_path)

    server = fake_server({"/coding/v1/usages": [(200, {"nothing_recognisable": True})]})
    monkeypatch.setattr(reader, "KIMI_ENDPOINT", server.url + "/coding/v1/usages")

    outcome = reader.probe_kimi()
    assert outcome["status"] == "shape-changed"


# ---------------------------------------------------------------------------
# Secrets never leak -- across every provider, in every surface this file
# writes to (records, spool, stdout).
# ---------------------------------------------------------------------------


def test_secret_never_appears_in_records_spool_or_output(
    tmp_path, monkeypatch, fake_server, capsys
):
    claude_token = "sk-ant-oat-DO-NOT-LEAK-CLAUDE"
    codex_token = "codex-DO-NOT-LEAK-CODEX"
    copilot_token = "gho_DO-NOT-LEAK-COPILOT"
    gemini_token = "ya29.DO-NOT-LEAK-GEMINI"
    kimi_token = "kimi-DO-NOT-LEAK-KIMI"

    _write_claude_credential(tmp_path / "claude.json", claude_token)
    monkeypatch.setattr(reader, "CLAUDE_CREDENTIAL_PATH", tmp_path / "claude.json")
    claude_server = fake_server(
        {"/u": [(200, {"five_hour": {"utilization": 1.0, "resets_at": None}})]}
    )
    monkeypatch.setattr(reader, "CLAUDE_ENDPOINT", claude_server.url + "/u")

    _write_codex_auth(tmp_path / "codex.json", codex_token)
    monkeypatch.setattr(reader, "CODEX_AUTH_PATH", tmp_path / "codex.json")
    codex_server = fake_server({"/u": [(200, {"rate_limit": {}})]})
    monkeypatch.setattr(reader, "CODEX_ENDPOINT", codex_server.url + "/u")

    _write_copilot_hosts(tmp_path / "hosts.json", copilot_token)
    monkeypatch.setattr(reader, "COPILOT_HOSTS_PATH", tmp_path / "hosts.json")
    monkeypatch.setattr(reader, "COPILOT_APPS_PATH", tmp_path / "apps-missing.json")
    copilot_server = fake_server({"/u": [(200, {"quota_snapshots": {}})]})
    monkeypatch.setattr(reader, "COPILOT_ENDPOINT", copilot_server.url + "/u")

    _write_gemini_credential(tmp_path / "gemini.json", gemini_token)
    monkeypatch.setattr(reader, "GEMINI_CREDENTIAL_PATH", tmp_path / "gemini.json")
    gemini_server = fake_server(
        {
            "loadCodeAssist": [(200, {})],
            "retrieveUserQuota": [(200, {"buckets": [{"modelId": "m", "remainingFraction": 0.4}]})],
        }
    )
    monkeypatch.setattr(reader, "GEMINI_ENDPOINT", gemini_server.url + "/v1internal")

    _write_kimi_credential(tmp_path / "kimi.json", kimi_token)
    monkeypatch.setattr(reader, "KIMI_CREDENTIAL_PATH", tmp_path / "kimi.json")
    kimi_server = fake_server({"/u": [(200, {"usage": {"limit": 10, "used": 3}})]})
    monkeypatch.setattr(reader, "KIMI_ENDPOINT", kimi_server.url + "/u")

    # No TOKENOMICS_ENDPOINT/TOKENOMICS_TOKEN: run_sync() spools but flush_spool() is a
    # no-op, which is exactly what lets this test inspect the spool file
    # afterwards instead of racing a real upload.
    monkeypatch.delenv(reader.TOKENOMICS_ENDPOINT_ENV, raising=False)
    monkeypatch.delenv(reader.TOKENOMICS_TOKEN_ENV, raising=False)

    summary = reader.run_sync(dry_run=False)
    reader.print_status()

    captured = capsys.readouterr()
    spool_contents = reader.SPOOL_PATH.read_text() if reader.SPOOL_PATH.exists() else ""

    for token in (claude_token, codex_token, copilot_token, gemini_token, kimi_token):
        assert token not in json.dumps(summary)
        assert token not in captured.out
        assert token not in spool_contents

    # And the positive control: the probe did see live windows, so this
    # is not a vacuous "nothing happened" pass.
    assert reader._read_jsonl(reader.SPOOL_PATH)
