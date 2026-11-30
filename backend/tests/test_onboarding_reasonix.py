"""Reasonix's onboarding descriptor.

Mirrors the fixture pattern in test_onboarding.py: a plain member reads
/onboarding/setup and the Reasonix entry's snippets must actually carry a
usable ingest key and the right shell/JSON content -- not a placeholder.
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


def test_reasonix_is_present_and_supported(as_member):
    descriptor = agent(setup_payload(as_member), "reasonix")
    assert descriptor["label"] == "Reasonix"
    assert descriptor["supported"] is True
    assert descriptor["verify"]["endpoint"] == "/api/v1/orgs/acme/onboarding/verify"


def test_the_plugin_install_snippet_carries_the_real_key_and_the_install_command(as_member):
    payload = setup_payload(as_member)
    descriptor = agent(payload, "reasonix")
    content = snippet(descriptor, "plugin-install")["content"]

    assert "REPLACE_WITH" not in content
    # A key is shown once, at issue -- a second /setup call would return the
    # placeholder, not this same value, so the key to check against comes
    # from the same payload the snippet was rendered from.
    raw_key = payload["ingest_key"]["value"]
    assert raw_key in content
    assert ENDPOINT in content
    assert "reasonix plugin install /opt/tokenomics/reasonix-tokenomics --yes" in content
    assert "/opt/tokenomics/cc_context.py" in content


def test_the_settings_json_snippet_parses_and_names_the_four_events(as_member):
    descriptor = agent(setup_payload(as_member), "reasonix")
    content = snippet(descriptor, "settings-json")["content"]

    settings = json.loads(content)
    assert set(settings["hooks"]) == {"PreToolUse", "PostToolUse", "SessionStart", "SessionEnd"}
    for phase in ("PreToolUse", "PostToolUse"):
        assert "reasonix" in settings["hooks"][phase][0]["command"]


def test_the_settings_json_snippet_carries_no_cost_caveat_in_its_step(as_member):
    payload = setup_payload(as_member)
    descriptor = agent(payload, "reasonix")
    steps = {step["id"]: step for step in descriptor["steps"]}
    detail = steps["settings"]["detail"].lower()
    assert "no cost" in detail or "no token" in detail


def test_reasonix_notes_cover_the_provider_entry_and_billing_surprises(as_member):
    notes = " ".join(agent(setup_payload(as_member), "reasonix")["notes"]).lower()
    assert "provider entry" in notes
    assert "own dated price table" in notes or "own price table" in notes
