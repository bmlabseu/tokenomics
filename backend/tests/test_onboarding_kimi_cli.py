"""Kimi CLI onboarding descriptor.

Fixtures and helpers mirror test_onboarding.py rather than importing from it,
same convention as test_onboarding_dsh.py and test_onboarding_goose.py.
"""

from __future__ import annotations

import tomllib

import pytest
from django.core.cache import cache

from accounts.models import Role
from onboarding.agent_configs import kimi_cli_hook_entries, kimi_cli_hooks_toml

pytestmark = pytest.mark.django_db

ENDPOINT = "https://tokenomics.acme.example"
HOOK_PATH = "/opt/tokenomics/hooks/cc_context.py"
SIDECAR_PATH = "/opt/tokenomics/adapters/kimi-cli-tokenomics/bin/tokenomics-kimi-cli-sidecar.py"


@pytest.fixture(autouse=True)
def _isolated(settings):
    settings.PUBLIC_BASE_URL = ENDPOINT
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def member(make_user, make_member, tenant_a):
    user = make_user("dev@acme.example")
    make_member(user, tenant_a, Role.MEMBER)
    return user


@pytest.fixture
def as_member(client, member):
    client.force_login(member)
    return client


def setup_payload(client, slug="acme") -> dict:
    response = client.get(f"/api/v1/orgs/{slug}/onboarding/setup")
    assert response.status_code == 200
    return response.json()


def agent(payload: dict, key: str) -> dict:
    return next(item for item in payload["agents"] if item["key"] == key)


def snippet(descriptor: dict, snippet_id: str) -> dict:
    return next(item for item in descriptor["snippets"] if item["id"] == snippet_id)


def test_kimi_cli_is_present_and_supported(as_member):
    descriptor = agent(setup_payload(as_member), "kimi_cli")
    assert descriptor["supported"] is True
    assert descriptor["label"] == "Kimi CLI"


def test_the_wind_down_notice_is_stated(as_member):
    """Kimi CLI's own README says the project is being wound down in favour
    of Kimi Code -- a developer picking an integration should know that
    before investing in it, not discover it later.
    """
    notes = " ".join(agent(setup_payload(as_member), "kimi_cli")["notes"]).lower()
    assert "kimi code" in notes
    assert "wound down" in notes


def test_shell_snippet_carries_the_key_and_endpoint(as_member):
    payload = setup_payload(as_member)
    raw = payload["ingest_key"]["value"]

    descriptor = agent(payload, "kimi_cli")
    content = snippet(descriptor, "shell")["content"]

    assert raw in content
    assert f"TOKENOMICS_ENDPOINT={ENDPOINT}" in content


def test_hooks_toml_snippet_is_valid_toml_matching_the_generator(as_member):
    descriptor = agent(setup_payload(as_member), "kimi_cli")
    content = snippet(descriptor, "hooks-toml")["content"]

    parsed = tomllib.loads(content)
    assert parsed["hooks"] == kimi_cli_hook_entries(HOOK_PATH, SIDECAR_PATH)


def test_verify_points_at_this_tenant(as_member):
    descriptor = agent(setup_payload(as_member), "kimi_cli")
    assert descriptor["verify"]["endpoint"] == "/api/v1/orgs/acme/onboarding/verify"


# ---------------------------------------------------------------------------
# kimi_cli_hook_entries() / kimi_cli_hooks_toml() -- called directly by the
# container e2e test too, so their shape is pinned here in isolation.
# ---------------------------------------------------------------------------


def test_kimi_cli_hook_entries_need_no_field_rename():
    """Unlike every other non-Claude-Code agent in this repo, Kimi CLI's own
    hook payload already matches cc_context.py's field names exactly -- so
    the only thing these entries need to get right is the command line, not
    a rename anywhere else.
    """
    entries = kimi_cli_hook_entries(HOOK_PATH, SIDECAR_PATH)
    events = {entry["event"] for entry in entries}
    assert events == {"PreToolUse", "PostToolUse", "SessionStart", "SessionEnd", "Stop"}


def test_kimi_cli_write_matcher_uses_the_real_tool_names():
    entries = kimi_cli_hook_entries(HOOK_PATH, SIDECAR_PATH)
    pre_tool_use = next(e for e in entries if e["event"] == "PreToolUse")
    assert pre_tool_use["matcher"] == "WriteFile|StrReplaceFile|Shell"


def test_kimi_cli_hooks_wires_both_cc_context_and_the_sidecar_at_session_end():
    """Two independent concerns (session/git attribution, usage) share
    SessionEnd -- kimi-cli supports more than one hook per event, and this
    must not collapse to just one of the two commands.
    """
    entries = kimi_cli_hook_entries(HOOK_PATH, SIDECAR_PATH)
    session_end_commands = {e["command"] for e in entries if e["event"] == "SessionEnd"}
    assert any(HOOK_PATH in cmd for cmd in session_end_commands)
    assert any(SIDECAR_PATH in cmd for cmd in session_end_commands)


def test_kimi_cli_hooks_toml_round_trips():
    rendered = kimi_cli_hooks_toml(HOOK_PATH, SIDECAR_PATH)
    parsed = tomllib.loads(rendered)
    assert parsed["hooks"] == kimi_cli_hook_entries(HOOK_PATH, SIDECAR_PATH)
