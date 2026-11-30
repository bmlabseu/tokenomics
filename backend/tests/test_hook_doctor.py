"""`cc_context.py --doctor`: the agent-side self-diagnosis.

Every failure mode of the hook is silent by design (invariant 10: it must
never break a session, which means it must never surface an error either).
That makes a customer's own "why is nothing arriving" unanswerable from the
hook's own behaviour -- the doctor exists to answer it from the same machine,
without ever touching the network for anything but the one bounded probe
this file exercises.

Reuses the patterns already established for this file: `sys.path.insert` +
`import cc_context as hook` (test_hook_spool_flush.py,
test_repo_scoping.py), a real local HTTPServer for the wire-level cases
(test_kimi_cli_sidecar.py), and a regex read of the hook's own source to pin
a constant it cannot import (test_repo_scoping.py's UNSCOPED check).
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agent" / "hooks"))
import cc_context as hook

HOOK_PATH = Path(hook.__file__)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _state_dir(tmp_path, monkeypatch):
    """Every test gets its own state dir, never the developer's real one."""
    monkeypatch.setattr(hook, "STATE_DIR", tmp_path)
    monkeypatch.setattr(hook, "SPOOL_PATH", tmp_path / "spool.jsonl")
    return tmp_path


@pytest.fixture(autouse=True)
def _no_real_env(monkeypatch):
    """A developer's own TOKENOMICS_* env must never leak into these assertions."""
    for name in (
        "TOKENOMICS_ENDPOINT",
        "TOKENOMICS_TOKEN",
        "TOKENOMICS_AGENT",
        "TOKENOMICS_LINE_ATTRIBUTION",
        "TOKENOMICS_REPO_ALLOW",
        "TOKENOMICS_COLLECT_LOCAL_REPOS",
        "TOKENOMICS_COLLECT_UNKNOWN_REPOS",
        "TOKENOMICS_HASH_PATHS",
        "TOKENOMICS_PATH_SALT",
    ):
        monkeypatch.delenv(name, raising=False)


# ---------------------------------------------------------------------------
# Token redaction
# ---------------------------------------------------------------------------


class TestRedaction:
    def test_only_the_last_four_characters_survive(self):
        assert hook._redact_token("sk-tokenomics-abcdef1234") == "...1234"

    def test_a_short_token_is_not_echoed_at_all(self):
        """Fewer than 4 characters would mean the redacted form IS the token."""
        assert hook._redact_token("abc") == "...set"

    def test_an_empty_token_redacts_to_empty(self):
        assert hook._redact_token("") == ""

    def test_the_raw_token_never_enters_the_report_dict(self, monkeypatch):
        monkeypatch.setenv("TOKENOMICS_TOKEN", "super-secret-value-do-not-leak")
        monkeypatch.setenv("TOKENOMICS_ENDPOINT", "http://127.0.0.1:1")  # nothing listens; fine

        report = hook.doctor_report()
        blob = json.dumps(report)

        assert "super-secret-value-do-not-leak" not in blob
        assert "...leak" in blob  # the redacted form is still visible


# ---------------------------------------------------------------------------
# credentials check
# ---------------------------------------------------------------------------


class TestCredentialsCheck:
    def test_both_unset_is_not_ok_and_blames_neither_alone(self):
        check = hook._check_credentials()
        assert check["ok"] is False
        assert "both unset" in check["hint"]

    def test_endpoint_only_blames_the_missing_token(self, monkeypatch):
        monkeypatch.setenv("TOKENOMICS_ENDPOINT", "http://example.test")
        check = hook._check_credentials()
        assert check["ok"] is False
        assert "TOKENOMICS_TOKEN is unset" in check["hint"]

    def test_token_only_blames_the_missing_endpoint(self, monkeypatch):
        monkeypatch.setenv("TOKENOMICS_TOKEN", "tok")
        check = hook._check_credentials()
        assert check["ok"] is False
        assert "TOKENOMICS_ENDPOINT is unset" in check["hint"]

    def test_both_set_is_ok(self, monkeypatch):
        monkeypatch.setenv("TOKENOMICS_ENDPOINT", "http://example.test")
        monkeypatch.setenv("TOKENOMICS_TOKEN", "tok")
        check = hook._check_credentials()
        assert check["ok"] is True
        assert check["hint"] == ""


# ---------------------------------------------------------------------------
# endpoint check: a real local server, one status code per case
# ---------------------------------------------------------------------------


class _ScriptedHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        self.server.requests.append(json.loads(body))
        status = self.server.status_code
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, fmt, *args):  # silence default stderr logging
        pass


@pytest.fixture
def scripted_server():
    server = HTTPServer(("127.0.0.1", 0), _ScriptedHandler)
    server.requests = []
    server.status_code = 200
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join(timeout=5)


def _endpoint_of(server) -> str:
    return f"http://127.0.0.1:{server.server_address[1]}"


class TestEndpointCheckMatrix:
    """2xx/401/429/5xx/timeout each get a distinct hint -- they point at
    different fixes, and folding them into one boolean would hide that."""

    @pytest.mark.parametrize("code", [200, 202, 204])
    def test_2xx_is_ok(self, scripted_server, code):
        scripted_server.status_code = code
        result = hook._probe_endpoint(_endpoint_of(scripted_server), "tok")
        assert result["ok"] is True
        assert result["hint"] == ""
        # The doctor's own contract: an empty batch, nothing else.
        assert scripted_server.requests == [{"records": []}]

    def test_401_blames_the_token(self, scripted_server):
        scripted_server.status_code = 401
        result = hook._probe_endpoint(_endpoint_of(scripted_server), "bad-tok")
        assert result["ok"] is False
        assert "token was rejected" in result["hint"].lower()

    def test_429_says_reachable_but_throttled(self, scripted_server):
        scripted_server.status_code = 429
        result = hook._probe_endpoint(_endpoint_of(scripted_server), "tok")
        assert result["ok"] is False
        assert "rate limited" in result["hint"].lower()
        assert "reachable" in result["hint"].lower()

    @pytest.mark.parametrize("code", [500, 502, 503])
    def test_5xx_says_server_error_not_a_client_problem(self, scripted_server, code):
        scripted_server.status_code = code
        result = hook._probe_endpoint(_endpoint_of(scripted_server), "tok")
        assert result["ok"] is False
        assert "server error" in result["hint"].lower()

    def test_a_refused_connection_is_distinct_from_a_timeout(self):
        """Nothing listens on this port -- a connection error, not a timeout."""
        result = hook._probe_endpoint("http://127.0.0.1:1", "tok")
        assert result["ok"] is False
        assert "connect" in result["hint"].lower()

    def test_a_hung_server_reports_a_timeout_hint(self, monkeypatch):
        """A real sleeping server would slow the suite; the timeout branch
        itself is exercised directly by making urlopen raise it, the same
        way a real deadline would surface to this function's except clause.
        """

        def fake_urlopen(request, timeout=None):
            raise TimeoutError("timed out")

        monkeypatch.setattr(hook.urllib.request, "urlopen", fake_urlopen)
        result = hook._probe_endpoint("http://127.0.0.1:9", "tok")
        assert result["ok"] is False
        assert "timed out" in result["detail"]
        assert "network path" in result["hint"].lower()

    def test_endpoint_check_reports_no_endpoint_without_touching_the_network(self):
        check = hook._check_endpoint()
        assert check["ok"] is False
        assert check["id"] == "endpoint"
        assert "Set TOKENOMICS_ENDPOINT" in check["hint"]


# ---------------------------------------------------------------------------
# status vocabulary (backend/onboarding/verify.py's ok/partial/waiting)
# ---------------------------------------------------------------------------


def _check(ok: bool) -> dict:
    return {"id": "x", "label": "x", "ok": ok, "detail": "", "hint": ""}


class TestDoctorStatusClassification:
    """`_doctor_status` in isolation: a real `doctor_report()` can never
    reach `waiting` on a normal developer machine (git and Python resolving
    is a host property, not a telemetry-flowing property), so this is
    exercised directly against synthetic check lists rather than through the
    full pipeline."""

    def test_none_ok_is_waiting(self):
        assert hook._doctor_status([_check(False), _check(False)]) == "waiting"

    def test_all_ok_is_ok(self):
        assert hook._doctor_status([_check(True), _check(True)]) == "ok"

    def test_a_mix_is_partial(self):
        assert hook._doctor_status([_check(True), _check(False)]) == "partial"

    def test_an_empty_check_list_is_waiting(self):
        """`any([])` is False, so zero checks reads the same as zero
        evidence of anything working -- 'waiting', not a false 'ok'."""
        assert hook._doctor_status([]) == "waiting"


class TestStatusVocabulary:
    def test_everything_healthy_is_ok(self, monkeypatch, scripted_server):
        scripted_server.status_code = 200
        monkeypatch.setenv("TOKENOMICS_ENDPOINT", _endpoint_of(scripted_server))
        monkeypatch.setenv("TOKENOMICS_TOKEN", "tok")

        report = hook.doctor_report()

        assert report["status"] == "ok"
        assert all(check["ok"] for check in report["checks"])

    def test_a_mix_of_pass_and_fail_is_partial(self, monkeypatch):
        # Credentials fail (nothing set), but git/python/state_dir/spool pass.
        monkeypatch.setenv("TOKENOMICS_ENDPOINT", "http://127.0.0.1:1")
        monkeypatch.setenv("TOKENOMICS_TOKEN", "tok")

        report = hook.doctor_report()

        assert report["status"] == "partial"

    def test_the_report_always_carries_the_full_shape(self):
        report = hook.doctor_report()
        assert set(report) == {
            "status",
            "generated_at",
            "current_agent",
            "checks",
            "env_overrides",
            "agents",
        }
        for check in report["checks"]:
            assert set(check) == {"id", "label", "ok", "detail", "hint"}


# ---------------------------------------------------------------------------
# per-agent config check: the two-stage verdict
# ---------------------------------------------------------------------------


class TestPerAgentCheck:
    def test_no_config_file_at_all_is_not_configured(self, tmp_path):
        missing = tmp_path / "nowhere" / "settings.json"
        row = hook._check_one_agent("claude_code", [(str(missing), "settings")])
        assert row["config_exists"] is False
        assert row["hook_entry"] is False
        assert "not configured" in row["verdict"]

    def test_a_config_file_that_never_mentions_the_hook_is_distinct(self, tmp_path):
        """Exists but says nothing about cc_context.py -- a different failure
        (and a different fix) from the file not existing at all."""
        settings = tmp_path / "settings.json"
        settings.write_text('{"some": "unrelated config"}')

        row = hook._check_one_agent("claude_code", [(str(settings), "settings")])

        assert row["config_exists"] is True
        assert row["hook_entry"] is False
        assert "not wired in" in row["verdict"]

    def test_a_config_file_naming_the_hook_is_configured(self, tmp_path):
        settings = tmp_path / "settings.json"
        settings.write_text('{"hooks": {"PreToolUse": "python3 /opt/tokenomics/cc_context.py"}}')

        row = hook._check_one_agent("claude_code", [(str(settings), "settings")])

        assert row["config_exists"] is True
        assert row["hook_entry"] is True
        assert row["verdict"] == "configured"

    def test_the_first_existing_candidate_path_wins(self, tmp_path):
        """Some agents have more than one place their config could live
        (e.g. claude_code's per-OS managed-settings fallbacks); the first one
        that exists is checked, not silently ignored in favour of the last."""
        first = tmp_path / "first.json"
        second = tmp_path / "second.json"
        second.write_text('{"hooks": "cc_context.py"}')
        first.write_text("{}")

        row = hook._check_one_agent("claude_code", [(str(first), "a"), (str(second), "b")])

        assert row["config_path"] == str(first)
        assert row["hook_entry"] is False


# ---------------------------------------------------------------------------
# DOCTOR_PROBE_ROOTS agreement with backend/onboarding/agent_configs.py
# ---------------------------------------------------------------------------


class TestProbeRootAgreement:
    """The hook is standalone and cannot import onboarding.agent_configs, so
    this constant is hand-duplicated -- exactly the situation UNSCOPED is
    already in (test_repo_scoping.py). A test reading both sides is what
    keeps a future path change in one from silently drifting from the other.
    """

    def test_the_constant_is_defined_the_way_this_test_reads_it(self):
        source = HOOK_PATH.read_text()
        assert "DOCTOR_PROBE_ROOTS" in source
        assert isinstance(hook.DOCTOR_PROBE_ROOTS, dict)
        assert hook.DOCTOR_PROBE_ROOTS, "DOCTOR_PROBE_ROOTS must not be empty"

    @pytest.mark.parametrize(
        "agent,constant_name",
        [
            ("codex", "codex"),
            ("copilot", "copilot"),
            ("cursor", "cursor"),
        ],
    )
    def test_agents_in_agent_configs_config_paths_agree(self, agent, constant_name):
        from onboarding import agent_configs

        expected = agent_configs.CONFIG_PATHS[constant_name]
        actual_paths = [path for path, _label in hook.DOCTOR_PROBE_ROOTS[agent]]
        assert expected in actual_paths, (
            f"{agent}: hook probes {actual_paths}, but agent_configs.CONFIG_PATHS says {expected!r}"
        )

    def test_reasonix_agrees_with_its_own_settings_path_constant(self):
        from onboarding import agent_configs

        actual_paths = [path for path, _label in hook.DOCTOR_PROBE_ROOTS["reasonix"]]
        assert agent_configs.REASONIX_SETTINGS_PATH in actual_paths

    def test_gemini_cli_agrees_with_its_own_settings_path_constant(self):
        from onboarding import agent_configs

        actual_paths = [path for path, _label in hook.DOCTOR_PROBE_ROOTS["gemini_cli"]]
        assert agent_configs.GEMINI_CLI_SETTINGS_PATH in actual_paths

    def test_qwen_code_agrees_with_its_own_settings_path_constant(self):
        from onboarding import agent_configs

        actual_paths = [path for path, _label in hook.DOCTOR_PROBE_ROOTS["qwen_code"]]
        assert agent_configs.QWEN_CODE_SETTINGS_PATH in actual_paths

    @pytest.mark.parametrize("agent", ["dsh", "kimi_cli", "goose", "claude_code"])
    def test_descriptor_literal_probe_roots_look_like_real_config_files(self, agent):
        """These four descriptors embed the hook path as a per-descriptor
        literal rather than a shared agent_configs constant (see each
        module's own HOOK_PATH); there is nothing shared to diff against, so
        this instead pins the one thing that must always be true: every
        candidate path is a real config file location (has a recognised
        config extension), not a placeholder or an empty string."""
        assert hook.DOCTOR_PROBE_ROOTS[agent], f"{agent} has no probe roots at all"
        assert all(
            path.endswith((".json", "hooks.json", "config.toml", ".yml", ".yaml"))
            for path, _label in hook.DOCTOR_PROBE_ROOTS[agent]
        )

    def test_every_known_agent_from_the_hook_is_covered_or_deliberately_absent(self):
        """opencode has no onboarding descriptor yet; every other agent this
        hook can identify itself as (agent_name()'s KNOWN_AGENTS) must have a
        row, or a developer running it gets no diagnosis at all."""
        covered = set(hook.DOCTOR_PROBE_ROOTS)
        missing = hook.KNOWN_AGENTS - covered - {"opencode"}
        assert not missing, f"KNOWN_AGENTS with no DOCTOR_PROBE_ROOTS entry: {missing}"


# ---------------------------------------------------------------------------
# exits 0 unconditionally, even on garbage
# ---------------------------------------------------------------------------


class TestExitsZero:
    def test_doctor_json_exits_0_with_garbage_env(self):
        # No embedded null byte: an OS environment cannot carry one (C
        # strings are null-terminated), so subprocess itself would reject it
        # before this hook ever saw it -- not a scenario worth pinning here.
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": "/nonexistent-home-xyz",
            "TOKENOMICS_ENDPOINT": "not a url at all!!!",
            "TOKENOMICS_TOKEN": "\x01\x02garbage�",
            "TOKENOMICS_STATE_DIR": "/nonexistent/no-such-parent/state",
        }
        result = subprocess.run(  # noqa: S603 -- fixed interpreter + fixed script path, no user input
            [sys.executable, str(HOOK_PATH), "--doctor", "--json"],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        assert result.returncode == 0
        # Still valid JSON despite every input being hostile.
        report = json.loads(result.stdout)
        assert report["status"] in ("ok", "partial", "waiting")

    def test_doctor_text_exits_0_with_no_env_at_all(self):
        result = subprocess.run(  # noqa: S603 -- fixed interpreter + fixed script path, no user input
            [sys.executable, str(HOOK_PATH), "--doctor"],
            capture_output=True,
            text=True,
            env={"PATH": "/usr/bin:/bin"},
            timeout=30,
        )
        assert result.returncode == 0
        assert "status:" in result.stdout


# ---------------------------------------------------------------------------
# The server side of the endpoint check: an empty batch must be accepted.
# ---------------------------------------------------------------------------


def test_the_ingest_endpoint_accepts_an_empty_records_batch():
    """`_probe_endpoint` above posts `{"records": []}` on purpose -- the
    smallest request that still exercises auth and routing. If the server
    ever started rejecting an empty list as a bad request, every doctor
    endpoint check would report the ingest path as broken when it is not.
    """
    from django.test import Client

    from tenants.models import IngestKey, Tenant

    tenant = Tenant.objects.create(slug="acme-doctor", name="Acme")
    _, raw_key = IngestKey.issue(tenant, "doctor-smoke")

    client = Client()
    result = client.post(
        "/api/v1/ingest/session-context",
        data={"records": []},
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw_key}",
    )

    assert 200 <= result.status_code < 300, result.content


def test_the_hooks_own_probe_url_matches_the_real_upload_path():
    """`_probe_endpoint`'s hardcoded path and `_post`'s (the real upload
    path) must be the same string, or the doctor could report the endpoint
    healthy while the real upload path 404s, or vice versa."""
    source = HOOK_PATH.read_text()
    paths = re.findall(r'"/api/v1/ingest/session-context"', source)
    assert len(paths) >= 2, "expected the doctor probe and the real _post to share one literal path"
