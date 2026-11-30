"""Gemini CLI's onboarding descriptor.

Mirrors the fixture pattern in test_onboarding.py and test_onboarding_reasonix.py.
Gemini CLI's settings.json is worth its own file because it merges three
concerns (auth, telemetry, hooks) that every other agent keeps in separate
files or separate env/config layers -- see onboarding/agent_configs.py's
module docstring on why it could not go through the shared `hook_config`.
"""

from __future__ import annotations

import json

import pytest

pytestmark = pytest.mark.django_db

ENDPOINT = "https://tokenomics.acme.example"


@pytest.fixture(autouse=True)
def _isolated(settings):
    from django.core.cache import cache

    settings.PUBLIC_BASE_URL = ENDPOINT
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def member(make_user, make_member, tenant_a):
    from accounts.models import Role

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


def test_gemini_cli_is_present_and_supported(as_member):
    descriptor = agent(setup_payload(as_member), "gemini_cli")
    assert descriptor["label"] == "Gemini CLI"
    assert descriptor["supported"] is True
    assert descriptor["verify"]["endpoint"] == "/api/v1/orgs/acme/onboarding/verify"


def test_the_settings_json_snippet_carries_auth_telemetry_and_hooks(as_member):
    descriptor = agent(setup_payload(as_member), "gemini_cli")
    content = snippet(descriptor, "settings-json")["content"]
    settings = json.loads(content)

    assert settings["security"]["auth"]["selectedType"] == "gemini-api-key"
    assert settings["security"]["folderTrust"]["enabled"] is False
    assert settings["telemetry"]["enabled"] is True
    assert settings["telemetry"]["logPrompts"] is False
    # No /v1/logs suffix: the real exporter appends the per-signal path
    # itself on the pinned release -- see the descriptor's notes.
    assert settings["telemetry"]["otlpEndpoint"] == ENDPOINT
    assert set(settings["hooks"]) == {"BeforeTool", "AfterTool", "SessionStart", "SessionEnd"}


def test_the_shell_snippet_carries_this_tenants_key_as_an_otlp_header(as_member):
    payload = setup_payload(as_member)
    descriptor = agent(payload, "gemini_cli")
    content = snippet(descriptor, "shell")["content"]
    raw_key = payload["ingest_key"]["value"]

    assert f"Authorization=Bearer {raw_key}" in content
    assert "REPLACE_WITH" not in content


def test_the_hook_command_names_the_agent_and_uses_phase_not_event_name(as_member):
    """settings.json cannot say --phase and rely on Gemini CLI's own event
    name (BeforeTool/AfterTool) to mean the same thing as Claude's -- the
    generated command must pass --phase explicitly either way.
    """
    descriptor = agent(setup_payload(as_member), "gemini_cli")
    settings = json.loads(snippet(descriptor, "settings-json")["content"])

    before = settings["hooks"]["BeforeTool"][0]["hooks"][0]["command"]
    after = settings["hooks"]["AfterTool"][0]["hooks"][0]["command"]
    assert "--agent gemini_cli" in before and "--phase snapshot" in before
    assert "--agent gemini_cli" in after and "--phase settle" in after
