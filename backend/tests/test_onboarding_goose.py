"""Goose onboarding descriptor.

Fixtures and helpers mirror test_onboarding.py rather than importing from it,
same convention as test_onboarding_dsh.py.
"""

from __future__ import annotations

import json

import pytest
from django.core.cache import cache

from accounts.models import Role
from onboarding.agent_configs import GOOSE_PLUGIN_MANIFEST, goose_hooks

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


def test_goose_is_present_and_supported(as_member):
    descriptor = agent(setup_payload(as_member), "goose")
    assert descriptor["supported"] is True
    assert descriptor["label"] == "Goose"


def test_span_derived_cost_is_stated_plainly(as_member):
    """The notes must say where cost comes from: the usage span, priced by Tokenomics.

    Goose reports no cost figure of its own, so the claim a buyer relies on is
    that Tokenomics derives it (CLAUDE.md invariant 5) from the span's token counts.
    """
    descriptor = agent(setup_payload(as_member), "goose")
    notes = " ".join(descriptor["notes"]).lower()
    assert "trace span" in notes
    assert "derives cost" in notes or "priced" in notes or "price book" in notes
    assert "goose itself reports no cost" in notes


def test_shell_snippet_carries_the_key_and_endpoint(as_member):
    payload = setup_payload(as_member)
    raw = payload["ingest_key"]["value"]

    descriptor = agent(payload, "goose")
    content = snippet(descriptor, "shell")["content"]

    assert f"Bearer {raw}" in content
    assert f"OTEL_EXPORTER_OTLP_ENDPOINT={ENDPOINT}" in content


def test_plugin_json_snippet_matches_the_shared_manifest(as_member):
    descriptor = agent(setup_payload(as_member), "goose")
    content = snippet(descriptor, "plugin-json")["content"]

    assert json.loads(content) == GOOSE_PLUGIN_MANIFEST


def test_hooks_json_snippet_matches_goose_hooks(as_member):
    descriptor = agent(setup_payload(as_member), "goose")
    content = snippet(descriptor, "hooks-json")["content"]

    assert json.loads(content) == goose_hooks("/opt/tokenomics/hooks/cc_context.py")


def test_verify_points_at_this_tenant(as_member):
    descriptor = agent(setup_payload(as_member), "goose")
    assert descriptor["verify"]["endpoint"] == "/api/v1/orgs/acme/onboarding/verify"


# ---------------------------------------------------------------------------
# goose_hooks() -- called directly by the end-to-end container test too, so
# its shape is pinned here in isolation.
# ---------------------------------------------------------------------------


def test_goose_hooks_uses_seconds_not_milliseconds_for_timeout():
    """The easy mistake: Reasonix's and Gemini CLI's near-identical-looking
    generators use milliseconds; Goose's own hooks.md documents seconds.
    Copy-pasting one of those timeout values here would silently give the
    snapshot hook a multi-hour budget instead of a few seconds.
    """
    rendered = goose_hooks("/opt/tokenomics/hooks/cc_context.py")

    snapshot = rendered["hooks"]["PreToolUse"][0]["hooks"][0]
    settle = rendered["hooks"]["PostToolUse"][0]["hooks"][0]
    assert snapshot["timeout"] <= 30
    assert settle["timeout"] <= 30


def test_goose_hooks_event_names_need_no_alias():
    """Unlike Gemini CLI (BeforeTool/AfterTool) or Qwen Code (session.start/
    session.end), Goose already spells every event Claude Code's way.
    """
    rendered = goose_hooks("/opt/tokenomics/hooks/cc_context.py")

    assert set(rendered["hooks"]) == {"PreToolUse", "PostToolUse", "SessionStart", "SessionEnd"}


def test_goose_hooks_write_matcher_covers_the_developer_extension():
    rendered = goose_hooks("/opt/tokenomics/hooks/cc_context.py")

    matcher = rendered["hooks"]["PreToolUse"][0]["matcher"]
    assert "developer__write" in matcher
    assert "developer__edit" in matcher
    assert "developer__shell" in matcher
