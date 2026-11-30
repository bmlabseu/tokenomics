"""Setup, verify and /api/v1/me. No network and no ClickHouse."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.utils import timezone

from accounts.models import Role
from ingest.models import Session, SessionInterval
from onboarding import verify
from onboarding.agents.base import KEY_PLACEHOLDER
from tenants.models import Developer, DeveloperIdentity, IngestKey, Team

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


@pytest.fixture
def admin(make_user, make_member, tenant_a):
    user = make_user("admin@acme.example")
    make_member(user, tenant_a, Role.ADMIN)
    return user


@pytest.fixture
def as_admin(client, admin):
    client.force_login(admin)
    return client


def setup_payload(client, slug="acme") -> dict:
    response = client.get(f"/api/v1/orgs/{slug}/onboarding/setup")
    assert response.status_code == 200
    return response.json()


def agent(payload: dict, key: str) -> dict:
    return next(item for item in payload["agents"] if item["key"] == key)


def snippet(descriptor: dict, snippet_id: str) -> dict:
    return next(item for item in descriptor["snippets"] if item["id"] == snippet_id)


# ---------------------------------------------------------------------------
# setup
# ---------------------------------------------------------------------------


def test_a_plain_member_can_read_their_own_setup(as_member):
    payload = setup_payload(as_member)
    assert [item["key"] for item in payload["agents"]] == [
        "claude_code",
        "codex",
        "copilot",
        "cursor",
        "gemini_cli",
        "qwen_code",
        "dsh",
        "reasonix",
        "goose",
        "kimi_cli",
        "aider",
        "cline",
        "kilo_code",
        "amp",
    ]


def test_the_claude_code_snippet_carries_this_tenants_key(as_member, tenant_a):
    payload = setup_payload(as_member)
    raw = payload["ingest_key"]["value"]

    assert payload["ingest_key"]["available"] is True
    assert raw.startswith("al_")
    assert IngestKey.objects.filter(tenant=tenant_a, prefix=raw[:12]).exists()

    managed = json.loads(snippet(agent(payload, "claude_code"), "managed-settings")["content"])
    env = managed["env"]

    assert env["OTEL_EXPORTER_OTLP_HEADERS"] == f"Authorization=Bearer {raw}"
    assert env["TOKENOMICS_TOKEN"] == raw
    assert env["OTEL_EXPORTER_OTLP_ENDPOINT"] == ENDPOINT
    assert env["TOKENOMICS_ENDPOINT"] == ENDPOINT


def test_the_snippet_keeps_prompt_collection_off(as_member):
    managed = json.loads(
        snippet(agent(setup_payload(as_member), "claude_code"), "managed-settings")["content"]
    )
    for name in (
        "OTEL_LOG_USER_PROMPTS",
        "OTEL_LOG_ASSISTANT_RESPONSES",
        "OTEL_LOG_TOOL_CONTENT",
        "OTEL_LOG_RAW_API_BODIES",
    ):
        assert name not in managed["env"]


def test_the_snippet_carries_hooks_and_no_template_comments(as_member):
    content = snippet(agent(setup_payload(as_member), "claude_code"), "managed-settings")["content"]
    managed = json.loads(content)

    assert "$comment" not in content
    assert set(managed["hooks"]) >= {"SessionStart", "SessionEnd", "PostToolUse"}


def test_no_placeholder_survives_into_a_rendered_snippet(as_member):
    payload = setup_payload(as_member)
    for descriptor in payload["agents"]:
        for item in descriptor["snippets"]:
            assert KEY_PLACEHOLDER not in item["content"], descriptor["key"]
            assert "app.example.com" not in item["content"], descriptor["key"]
            assert "REPLACE_WITH" not in item["content"], descriptor["key"]


def test_resource_attributes_appear_only_when_a_team_is_known(as_member, member, tenant_a):
    managed = json.loads(
        snippet(agent(setup_payload(as_member), "claude_code"), "managed-settings")["content"]
    )
    assert "OTEL_RESOURCE_ATTRIBUTES" not in managed["env"]

    team = Team.objects.create(
        tenant=tenant_a, external_id="platform", name="Platform", cost_center="cc 42"
    )
    member.memberships.update(team=team)
    cache.clear()

    managed = json.loads(
        snippet(agent(setup_payload(as_member), "claude_code"), "managed-settings")["content"]
    )
    # Spaces are not legal in a resource attribute value.
    assert managed["env"]["OTEL_RESOURCE_ATTRIBUTES"] == "team.id=platform,cost_center=cc_42"


def test_claude_code_notes_cover_the_two_rollout_surprises(as_member):
    notes = " ".join(agent(setup_payload(as_member), "claude_code")["notes"]).lower()
    assert "admin console" in notes and "no mdm" in notes
    assert "otel_exporter_otlp_endpoint" in notes and "exits" in notes


def test_an_announcement_is_ready_to_paste(as_member):
    body = snippet(agent(setup_payload(as_member), "claude_code"), "announcement")["content"]
    assert "approve" in body.lower()
    assert ENDPOINT in body


def test_codex_is_configured_by_file_not_environment(as_member):
    descriptor = agent(setup_payload(as_member), "codex")
    toml = snippet(descriptor, "config-toml")["content"]

    assert descriptor["supported"] is True
    assert "otlp-http" in toml
    assert f'endpoint = "{ENDPOINT}/v1/logs"' in toml
    assert f'endpoint = "{ENDPOINT}/v1/metrics"' in toml
    assert 'protocol = "binary"' in toml
    assert "log_user_prompt = false" in toml
    # Endpoint, headers and protocol come from the file only.
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in toml
    assert any("no cost" in note for note in descriptor["notes"])


def test_codex_wires_the_git_context_hook(as_member):
    """Codex fully supports the hook through agent_configs.hook_config --
    leaving it unwired (as codex.py once did) means Codex tenants get OTLP
    cost with no git-context attribution at all."""
    descriptor = agent(setup_payload(as_member), "codex")
    hooks = json.loads(snippet(descriptor, "hooks-json")["content"])["hooks"]

    assert set(hooks) == {"PreToolUse", "PostToolUse", "SessionStart", "SessionEnd"}
    pre_hook = hooks["PreToolUse"][0]["hooks"][0]
    assert pre_hook["args"][0] == "/opt/tokenomics/hooks/cc_context.py"
    assert "--agent" in pre_hook["args"] and "codex" in pre_hook["args"]
    assert "--phase" in pre_hook["args"] and "snapshot" in pre_hook["args"]


def test_codex_verify_command_runs_the_hook_doctor_too(as_member):
    descriptor = agent(setup_payload(as_member), "codex")
    command = descriptor["verify"]["command"]

    assert 'codex exec "say hello"' in command
    assert "python3 /opt/tokenomics/hooks/cc_context.py --doctor" in command


def test_codex_notes_disclose_the_sandbox_filesystem_blocker(as_member):
    """Wiring the hook is still worth doing even though the pinned Codex CLI's
    own exec sandbox currently blocks the hook from writing its spool file --
    but a customer who reads only the snippet, not the container test, needs
    to hear that from the descriptor itself."""
    notes = " ".join(agent(setup_payload(as_member), "codex")["notes"]).lower()
    assert "sandbox" in notes
    assert "no writable view" in notes or "filesystem" in notes


def test_cursor_is_supported_via_the_local_reader_with_honest_notes(as_member):
    """Cursor still has no client-side OTLP exporter, but Feature 5's local
    reader (agent/readers/local_usage.py) makes it supported now -- the
    Admin API stays available as an alternative for what the reader cannot
    provide (per-repo attribution)."""
    descriptor = agent(setup_payload(as_member), "cursor")

    assert descriptor["supported"] is True
    assert descriptor["snippets"] != []
    assert descriptor["alternative"]["kind"] == "connector"
    notes = " ".join(descriptor["notes"]).lower()
    assert "__unallocated__" in notes
    assert "estimat" in notes
    assert "timestamp" in notes


def test_cursor_reader_snippets_use_a_concrete_path_not_a_placeholder(as_member):
    """Mirrors the hook-wired descriptors' own HOOK_PATH constants (e.g.
    gemini_cli.HOOK_PATH): agent/readers/local_usage.py is never served by
    Django either (see cursor.py's module docstring), so it needs the same
    concrete, documented on-disk path rather than "/path/to/local_usage.py"."""
    descriptor = agent(setup_payload(as_member), "cursor")
    cron = snippet(descriptor, "cron")["content"]
    status = snippet(descriptor, "status")["content"]

    assert "/opt/tokenomics/readers/local_usage.py" in cron
    assert "/opt/tokenomics/readers/local_usage.py" in status
    assert "/path/to/local_usage.py" not in cron
    assert (
        descriptor["verify"]["command"] == "python3 /opt/tokenomics/readers/local_usage.py --status"
    )


@pytest.mark.parametrize("key", ["aider", "cline", "kilo_code", "amp"])
def test_unsupported_agents_are_present_and_say_why(as_member, key):
    """Aider (PostHog, not OTLP), Cline/Kilo Code (VS Code extension, no
    per-machine config file) and Amp (SaaS-only telemetry) are each
    unsupported for a different, specific reason -- a missing tab would read
    as "we forgot", same as Cursor's own descriptor argues.
    """
    descriptor = agent(setup_payload(as_member), key)

    assert descriptor["supported"] is False
    assert descriptor["snippets"] == []
    assert descriptor["reason"]
    assert descriptor["notes"]


def test_copilot_locks_content_capture_off(as_member):
    descriptor = agent(setup_payload(as_member), "copilot")
    telemetry = json.loads(snippet(descriptor, "managed-settings")["content"])["telemetry"]

    assert descriptor["supported"] is True
    assert telemetry["captureContent"] is False
    assert telemetry["lockCaptureContent"] is True
    assert telemetry["headers"]["Authorization"].startswith("Bearer al_")


def test_copilot_reader_snippet_uses_a_concrete_path_not_a_placeholder(as_member):
    descriptor = agent(setup_payload(as_member), "copilot")
    cron = snippet(descriptor, "local-reader-cron")["content"]

    assert "/opt/tokenomics/readers/local_usage.py" in cron
    assert "/path/to/local_usage.py" not in cron


def test_copilot_local_reader_step_discloses_it_stands_down_for_otlp(as_member):
    """The reader auto-detects Copilot's first-party OTLP export and skips
    every local source rather than double-counting under two request_ids --
    a developer who only reads this page, not agent/readers/local_usage.py,
    still needs to know that before wiring up both paths."""
    descriptor = agent(setup_payload(as_member), "copilot")
    local_reader_step = next(s for s in descriptor["steps"] if s["id"] == "local-reader")

    detail = local_reader_step["detail"].lower()
    assert "stands" in detail or "skip" in detail
    assert "otlp" in detail
    assert "--copilot-anyway" in local_reader_step["detail"]


def test_every_agent_points_verification_at_this_tenant(as_member):
    for descriptor in setup_payload(as_member)["agents"]:
        assert descriptor["verify"]["endpoint"] == "/api/v1/orgs/acme/onboarding/verify"


# ---------------------------------------------------------------------------
# ingest keys
# ---------------------------------------------------------------------------


def test_a_reload_after_issue_shows_the_placeholder_not_the_key(as_member, tenant_a):
    first = setup_payload(as_member)["ingest_key"]["value"]

    payload = setup_payload(as_member)
    assert payload["ingest_key"] == {
        "value": KEY_PLACEHOLDER,
        "available": False,
        "label": "onboarding:dev@acme.example",
    }
    # The machine already configured with `first` keeps working, and reading
    # it back did not mint a second key.
    assert IngestKey.objects.get(prefix=first[:12]).revoked_at is None
    assert IngestKey.objects.filter(tenant=tenant_a, revoked_at__isnull=True).count() == 1


def test_the_plaintext_key_is_not_written_to_the_cache(as_member, tenant_a, member):
    setup_payload(as_member)

    # The old cache key by name: nothing in keys.py writes to the cache any
    # more, by any name. (The session backend is cached_db, so the store is
    # not otherwise empty -- checking a fixed name is the meaningful part.)
    assert cache.get(f"onboarding_key:{tenant_a.pk}:{member.pk}") is None
    assert not any("onboarding_key" in str(entry_key) for entry_key in cache._cache)


def test_asking_for_a_new_key_revokes_the_old_one(as_admin, tenant_a):
    first = setup_payload(as_admin)["ingest_key"]["value"]

    response = as_admin.post("/api/v1/orgs/acme/onboarding/key")
    assert response.status_code == 201
    second = response.json()["value"]

    assert second != first
    assert IngestKey.objects.get(prefix=first[:12]).revoked_at is not None
    assert IngestKey.objects.get(prefix=second[:12]).revoked_at is None


def test_a_member_cannot_rotate_the_organisations_ingest_key(as_member, tenant_a):
    """Rotation revokes the key every laptop in the fleet is using.

    It was open to any membership, so anyone invited to look at a dashboard
    could silently stop the organisation reporting -- and the failure would
    look like the agents breaking, not like someone pressing a button.
    """
    first = setup_payload(as_member)["ingest_key"]["value"]

    response = as_member.post("/api/v1/orgs/acme/onboarding/key")

    assert response.status_code == 403
    assert IngestKey.objects.get(prefix=first[:12]).revoked_at is None, "the old key was revoked"


# ---------------------------------------------------------------------------
# verify
# ---------------------------------------------------------------------------


@pytest.fixture
def no_clickhouse(monkeypatch):
    """Answer every ClickHouse probe with 'nothing seen'."""

    def _install(last_seen=None):
        monkeypatch.setattr(verify, "_last_seen", lambda *a, **k: (last_seen, ""))

    return _install


def test_verify_waits_before_anything_has_arrived(as_member, no_clickhouse):
    no_clickhouse()
    body = as_member.post("/api/v1/orgs/acme/onboarding/verify").json()

    assert body["status"] == "waiting"
    assert body["poll_after_seconds"] > 0
    assert [check["id"] for check in body["checks"]] == [
        "otlp_logs",
        "otlp_metrics",
        "hook_records",
        "repo_resolved",
        "identity_matched",
    ]


def test_every_failing_check_explains_itself(as_member, no_clickhouse):
    no_clickhouse()
    for check in as_member.post("/api/v1/orgs/acme/onboarding/verify").json()["checks"]:
        assert check["ok"] is False
        assert len(check["hint"]) > 40, check["id"]


def test_a_hook_record_without_a_repo_is_a_partial_pass(as_member, no_clickhouse, tenant_a):
    no_clickhouse()
    now = timezone.now()
    Session.objects.create(tenant=tenant_a, session_id="s1", started_at=now, last_seen_at=now)

    body = as_member.post("/api/v1/orgs/acme/onboarding/verify").json()
    checks = {check["id"]: check for check in body["checks"]}

    assert body["status"] == "partial"
    assert checks["hook_records"]["ok"] is True
    assert checks["hook_records"]["last_seen"] is not None
    assert checks["repo_resolved"]["ok"] is False
    assert "git working tree" in checks["repo_resolved"]["hint"]


def test_a_resolved_repo_passes(as_member, no_clickhouse, tenant_a):
    no_clickhouse()
    now = timezone.now()
    session = Session.objects.create(
        tenant=tenant_a, session_id="s1", started_at=now, last_seen_at=now
    )
    SessionInterval.objects.create(
        tenant=tenant_a,
        session=session,
        seq=0,
        repo_key="github.com/acme/api",
        valid_from=now,
    )

    checks = {
        check["id"]: check
        for check in as_member.post("/api/v1/orgs/acme/onboarding/verify").json()["checks"]
    }
    assert checks["repo_resolved"]["ok"] is True


def test_an_old_interval_is_outside_the_window(as_member, no_clickhouse, tenant_a):
    no_clickhouse()
    stale = timezone.now() - timedelta(hours=verify.WINDOW_HOURS + 1)
    session = Session.objects.create(
        tenant=tenant_a, session_id="s1", started_at=stale, last_seen_at=stale
    )
    SessionInterval.objects.create(
        tenant=tenant_a, session=session, seq=0, repo_key="github.com/acme/api", valid_from=stale
    )

    checks = {
        check["id"]: check
        for check in as_member.post("/api/v1/orgs/acme/onboarding/verify").json()["checks"]
    }
    assert checks["repo_resolved"]["ok"] is False


def test_identity_passes_once_the_address_is_linked(as_member, no_clickhouse, tenant_a):
    no_clickhouse()
    developer = Developer.objects.create(tenant=tenant_a, display_name="Dev")
    DeveloperIdentity.objects.create(
        tenant=tenant_a,
        developer=developer,
        kind=DeveloperIdentity.Kind.ANTHROPIC_EMAIL,
        value="Dev@Acme.Example",
    )

    checks = {
        check["id"]: check
        for check in as_member.post("/api/v1/orgs/acme/onboarding/verify").json()["checks"]
    }
    assert checks["identity_matched"]["ok"] is True


def test_an_unreachable_fact_store_is_a_hint_not_a_500(as_member, monkeypatch):
    def explode(*args, **kwargs):
        raise RuntimeError("clickhouse is down")

    monkeypatch.setattr(verify.TenantQuery, "run", explode)

    response = as_member.post("/api/v1/orgs/acme/onboarding/verify")
    checks = {check["id"]: check for check in response.json()["checks"]}

    assert response.status_code == 200
    assert "could not reach" in checks["otlp_logs"]["hint"]


# ---------------------------------------------------------------------------
# /api/v1/me
# ---------------------------------------------------------------------------


def test_me_reports_role_and_resolved_flags(as_member):
    body = as_member.get("/api/v1/me").json()

    assert body["user"]["email"] == "dev@acme.example"
    assert body["active_tenant"] == {"slug": "acme", "name": "Acme"}
    assert body["role"] == Role.MEMBER
    assert body["features"]["organizations:sso"] is False
    assert body["features"]["organizations:api-keys"] is True


def test_me_lists_every_membership(as_member, member, make_member, tenant_b):
    make_member(member, tenant_b, Role.ADMIN)
    body = as_member.get("/api/v1/me").json()

    assert {item["tenant"]["slug"]: item["role"] for item in body["memberships"]} == {
        "acme": Role.MEMBER,
        "globex": Role.ADMIN,
    }


def test_me_switches_the_active_tenant(as_member, member, make_member, tenant_b):
    make_member(member, tenant_b, Role.ADMIN)

    body = as_member.post(
        "/api/v1/me", {"active_tenant": "globex"}, content_type="application/json"
    ).json()
    assert body["active_tenant"]["slug"] == "globex"
    assert body["role"] == Role.ADMIN

    assert as_member.get("/api/v1/me").json()["active_tenant"]["slug"] == "globex"


def test_me_refuses_a_tenant_the_caller_is_not_in(as_member, tenant_b):
    response = as_member.post(
        "/api/v1/me", {"active_tenant": "globex"}, content_type="application/json"
    )
    assert response.status_code == 403


def test_me_carries_the_policy_and_capabilities_a_client_needs(as_admin):
    """The gap this closed: a policy value smuggled through /teams instead.

    Before this, the only way the SPA could learn "your organisation reports
    groups of 5 or more" was to fetch /teams and read min_group_size off an
    unrelated response. /me now carries it directly.
    """
    body = as_admin.get("/api/v1/me").json()

    assert body["policy"] == {
        "reporting_granularity": "team_only",
        "min_group_size": 5,
        "collect_line_attribution": False,
    }
    assert body["capabilities"]["members.write"] is True
    # Owner-only: administering the tenant and widening what it reports about
    # people are deliberately different powers, and this fixture's role is
    # admin rather than owner.
    assert body["capabilities"]["policy.write"] is False


def test_a_plain_member_has_a_narrower_capability_set(as_member):
    body = as_member.get("/api/v1/me").json()

    assert body["capabilities"]["members.write"] is False
    assert body["capabilities"]["policy.write"] is False
    assert body["capabilities"]["billing.read"] is True, "everyone reads cost totals"


def test_capabilities_agree_with_the_query_layers_own_answer(as_member, tenant_a):
    """Two implementations of "can this role see individuals" must never disagree.

    developers.read.all is computed by calling analytics.queries.Scope, not by
    re-deriving the rule -- if it ever stops doing that, this catches the drift
    before the /developers endpoint and /me start telling two different stories.
    """
    from analytics.queries import Scope

    body = as_member.get("/api/v1/me").json()
    expected = Scope(policy=tenant_a.policy, role=Role.MEMBER).individuals_allowed

    assert body["capabilities"]["developers.read.all"] == expected


def test_the_response_declares_every_field_the_schema_promises(as_admin):
    """Bug 13: MeResponseSerializer had drifted from the real response on four
    of five top-level fields -- flat email/display_name where the response
    nested them under `user`, active_tenant declared as a bare string where the
    response sends a dict, `role` missing from the schema entirely. Anything
    generated from the OpenAPI schema was wrong.

    A parametrized structural check rather than one full-body equality assert,
    so adding a field to the real response fails this test immediately instead
    of only when someone remembers to update the serializer by hand.
    """
    from onboarding.views import MeResponseSerializer

    body = as_admin.get("/api/v1/me").json()
    declared = set(MeResponseSerializer().get_fields())

    assert set(body) == declared


def test_me_needs_a_signed_in_user(client):
    assert client.get("/api/v1/me").status_code in (401, 403)


def test_the_snippet_carries_the_organisations_own_repository_scope(as_member, tenant_a):
    """A laptop must be able to enforce this before it has ever reached us.

    The live policy rides the ingest response, but that is only available once
    the machine has uploaded something. What ships in the file is what makes
    the first session correct, so it is rendered from the tenant's real
    repository owners rather than left as a placeholder to fill in.
    """
    from vcs import scoping
    from vcs.models import Repository

    Repository.objects.create(tenant=tenant_a, repo_key="github.com/acme/billing")
    scoping.invalidate(tenant_a.pk)

    env = json.loads(
        snippet(agent(setup_payload(as_member), "claude_code"), "managed-settings")["content"]
    )["env"]

    assert env["TOKENOMICS_REPO_ALLOW"] == "github.com/acme/*"
    assert env["TOKENOMICS_COLLECT_LOCAL_REPOS"] == "0"


def test_the_snippet_names_owners_and_never_repositories(as_member, tenant_a):
    """The developer already knows `github.com/acme`. The inventory under it is
    not theirs to receive, and the hook does not need it to classify."""
    from vcs import scoping
    from vcs.models import Repository

    Repository.objects.create(tenant=tenant_a, repo_key="github.com/acme/project-condor")
    scoping.invalidate(tenant_a.pk)

    content = snippet(agent(setup_payload(as_member), "claude_code"), "managed-settings")["content"]

    assert "project-condor" not in content
