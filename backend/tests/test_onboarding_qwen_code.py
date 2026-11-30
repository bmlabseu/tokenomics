"""Qwen Code's onboarding descriptor.

Mirrors test_onboarding_gemini_cli.py's pattern. Qwen Code is a Gemini CLI
fork not yet verified against a real binary -- see
otlp/dialects/qwen_code.py's module docstring -- so these tests pin the
descriptor's own, documented-from-upstream-docs behaviour rather than a
container-confirmed one.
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


def test_qwen_code_is_present_and_supported(as_member):
    descriptor = agent(setup_payload(as_member), "qwen_code")
    assert descriptor["label"] == "Qwen Code"
    assert descriptor["supported"] is True
    assert descriptor["verify"]["endpoint"] == "/api/v1/orgs/acme/onboarding/verify"


def test_the_settings_json_snippet_carries_telemetry_and_hooks(as_member):
    descriptor = agent(setup_payload(as_member), "qwen_code")
    content = snippet(descriptor, "settings-json")["content"]
    settings = json.loads(content)

    assert settings["telemetry"]["enabled"] is True
    assert settings["telemetry"]["logPrompts"] is False
    assert settings["telemetry"]["otlpEndpoint"] == ENDPOINT
    assert set(settings["hooks"]) == {"PreToolUse", "PostToolUse", "session.start", "session.end"}


def test_the_shell_snippet_carries_this_tenants_key(as_member):
    payload = setup_payload(as_member)
    descriptor = agent(payload, "qwen_code")
    content = snippet(descriptor, "shell")["content"]
    raw_key = payload["ingest_key"]["value"]

    assert f"Authorization=Bearer {raw_key}" in content
    assert "REPLACE_WITH" not in content


def test_notes_disclose_that_this_is_unverified(as_member):
    """The one thing every note in this descriptor must not let a reader
    miss: unlike its siblings, this integration was built from documentation
    only, not a real container run.
    """
    descriptor = agent(setup_payload(as_member), "qwen_code")
    notes = " ".join(descriptor["notes"]).lower()
    assert "not yet verified" in notes or "not verified" in notes
