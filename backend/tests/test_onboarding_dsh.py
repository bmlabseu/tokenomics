"""dsh (DeepSeek Harness) onboarding descriptor.

Fixtures and helpers mirror test_onboarding.py rather than importing from it,
so this file stays independently readable and the two suites never couple
through shared mutable state.
"""

from __future__ import annotations

import pytest
from django.core.cache import cache

from accounts.models import Role
from onboarding.agents import dsh
from onboarding.agents.base import SetupContext

pytestmark = pytest.mark.django_db

ENDPOINT = "https://tokenomics.acme.example"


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


def test_dsh_is_present_and_supported(as_member):
    descriptor = agent(setup_payload(as_member), "dsh")
    assert descriptor["supported"] is True
    assert descriptor["label"] == "DeepSeek Harness (dsh)"


def test_the_cordis_patch_snippet_carries_the_key_url_and_plugin(as_member):
    payload = setup_payload(as_member)
    raw = payload["ingest_key"]["value"]

    descriptor = agent(payload, "dsh")
    content = snippet(descriptor, "cordis-patch")["content"]

    assert f'Bearer {raw}"' in content
    assert f"{ENDPOINT}/v1/logs" in content
    assert "/opt/tokenomics/dsh-tokenomics.mjs" in content
    assert "mode: FULL" in content


def test_env_only_snippet_carries_no_key(as_member):
    descriptor = agent(setup_payload(as_member), "dsh")
    content = snippet(descriptor, "env-only")["content"]

    payload = setup_payload(as_member)
    raw = payload["ingest_key"]["value"]

    assert raw not in content
    assert "Authorization:" not in content
    assert "DSH_TELEMETRY_MODE=FULL" in content
    assert f"{ENDPOINT}/v1/logs" in content


def test_verify_points_at_this_tenant(as_member):
    descriptor = agent(setup_payload(as_member), "dsh")
    assert descriptor["verify"]["endpoint"] == "/api/v1/orgs/acme/onboarding/verify"


# ---------------------------------------------------------------------------
# cordis_patch() -- called directly by the end-to-end container test, so its
# signature and rendering are exercised here in isolation.
# ---------------------------------------------------------------------------


def _context(**overrides) -> SetupContext:
    defaults = {
        "tenant_slug": "acme",
        "tenant_name": "Acme",
        "endpoint": ENDPOINT,
        "ingest_key": "al_test000000000000000000000000",
        "ingest_key_available": True,
    }
    defaults.update(overrides)
    return SetupContext(**defaults)


def test_cordis_patch_default_rendering():
    content = dsh.cordis_patch(_context())

    assert "- id: session-telemetry-otel" in content
    assert "mode: FULL" in content
    assert f"url: {ENDPOINT}/v1/logs" in content
    assert 'Authorization: "Bearer al_test000000000000000000000000"' in content
    assert "- insert:" in content
    assert "- id: tokenomics" in content
    assert "name: /opt/tokenomics/dsh-tokenomics.mjs" in content
    assert "processor:" not in content


def test_cordis_patch_honours_overrides():
    content = dsh.cordis_patch(
        _context(),
        plugin_path="/custom/dsh-tokenomics.mjs",
        logs_url="https://collector.internal/v1/logs",
        scheduled_delay_ms=200,
    )

    assert "url: https://collector.internal/v1/logs" in content
    assert f"url: {ENDPOINT}/v1/logs" not in content
    assert "name: /custom/dsh-tokenomics.mjs" in content
    assert "processor:" in content
    assert "scheduledDelayMillis: 200" in content
