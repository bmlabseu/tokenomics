"""Every privileged action leaves an append-only, tenant-scoped audit event.

The claim under test: an owner, admin or DPA asking "who changed X, and when"
can be answered from `AuditEvent` alone, for every write these endpoints
already expose -- and that answering it never means storing a secret.
"""

from __future__ import annotations

import inspect
import json
import re
from pathlib import Path

import pytest

from accounts.models import Role
from audit.models import AuditEvent, Immutable
from audit.record import record
from identity import api
from identity import views as identity_views
from identity.models import Account, Method, UnresolvedIdentity, User
from onboarding import views as onboarding_views
from tenants import views as tenants_views

pytestmark = pytest.mark.django_db

POLICY = "/api/v1/orgs/acme/settings/policy"
INVITE = "/api/v1/orgs/acme/settings/members/invite"
KEY = "/api/v1/orgs/acme/onboarding/key"
UNRESOLVED = "/api/v1/orgs/acme/identity/unresolved"
DOMAINS = "/api/v1/orgs/acme/identity/domains"
AUDIT = "/api/v1/orgs/acme/settings/audit"


@pytest.fixture
def owner(client, make_user, make_member, tenant_a):
    user = make_user("owner@acme.example")
    make_member(user, tenant_a, Role.OWNER)
    client.force_login(user)
    return user


@pytest.fixture
def admin(client, make_user, make_member, tenant_a):
    user = make_user("admin@acme.example")
    make_member(user, tenant_a, Role.ADMIN)
    client.force_login(user)
    return user


@pytest.fixture
def member(client, make_user, make_member, tenant_a):
    user = make_user("member@acme.example")
    make_member(user, tenant_a, Role.MEMBER)
    client.force_login(user)
    return user


def events(**filters):
    return list(AuditEvent.objects.filter(**filters))


# --- policy ------------------------------------------------------------------


def test_changing_the_policy_records_before_and_after(client, tenant_a, owner):
    tenant_a.policy.min_group_size = 5
    tenant_a.policy.save(update_fields=["min_group_size"])

    response = client.patch(POLICY, data={"min_group_size": 3}, content_type="application/json")
    assert response.status_code == 200

    rows = events(tenant=tenant_a, action="policy.changed")
    assert len(rows) == 1
    row = rows[0]
    assert row.before == {"min_group_size": 5}
    assert row.after == {"min_group_size": 3}
    assert row.actor_label == "owner@acme.example"


# --- ingest key ----------------------------------------------------------------


def test_rotating_the_ingest_key_never_records_the_key(client, tenant_a, admin):
    response = client.post(KEY)
    assert response.status_code == 201
    raw = response.json()["value"]

    rows = events(tenant=tenant_a, action="ingest_key.rotated")
    assert len(rows) == 1
    assert raw not in json.dumps(rows[0].after)


# --- invitations ---------------------------------------------------------------


def test_inviting_records_the_role_but_not_the_token(client, tenant_a, admin):
    response = client.post(
        INVITE,
        data={"email": "new@acme.example", "role": Role.MEMBER},
        content_type="application/json",
    )
    assert response.status_code == 201

    rows = events(tenant=tenant_a, action="member.invited")
    assert len(rows) == 1
    assert rows[0].after["role"] == Role.MEMBER
    assert "token" not in rows[0].after


# --- identity console ------------------------------------------------------


def person(tenant, name="Ada", email="ada@acme.example") -> User:
    from tenants.models import Developer

    developer = Developer.objects.create(tenant=tenant, display_name=name)
    return User.objects.create(tenant=tenant, name=name, primary_email=email, developer=developer)


def stranded(tenant, value="ada@contractor.example", proposed=None) -> UnresolvedIdentity:
    account = api.ensure_account(tenant, kind=Account.Kind.EMAIL, value=value, source="otlp")
    return UnresolvedIdentity.objects.create(
        account=account,
        proposed_user=proposed,
        proposed_method=Method.LOCAL_PART if proposed else "",
        proposed_confidence=0.4 if proposed else None,
    )


def test_confirming_and_unlinking_an_identity_are_both_recorded(client, tenant_a, admin):
    ada = person(tenant_a)
    row = stranded(tenant_a, proposed=ada)

    confirm = client.post(f"{UNRESOLVED}/{row.account_id}/confirm", content_type="application/json")
    assert confirm.status_code == 200

    unlink = client.delete(f"/api/v1/orgs/acme/identity/accounts/{row.account_id}/link")
    assert unlink.status_code == 204

    confirmed = events(tenant=tenant_a, action="identity.confirmed")
    unlinked = events(tenant=tenant_a, action="identity.unlinked")
    assert len(confirmed) == 1
    assert len(unlinked) == 1
    assert confirmed[0].target_type == "Account"
    assert unlinked[0].target_type == "Account"


def test_a_refused_confirm_records_nothing(client, tenant_a, admin):
    """No proposal, no user_id: a 400 the caller can fix, and nothing happened."""
    row = stranded(tenant_a)

    response = client.post(
        f"{UNRESOLVED}/{row.account_id}/confirm", content_type="application/json"
    )

    assert response.status_code == 400
    assert events(tenant=tenant_a, action="identity.confirmed") == []


# --- verified domains --------------------------------------------------------


def test_adding_and_removing_a_domain_are_recorded(client, tenant_a, admin):
    added = client.post(DOMAINS, data={"domain": "acme.example"}, content_type="application/json")
    assert added.status_code == 201
    domain_id = added.json()["id"]

    removed = client.delete(f"{DOMAINS}/{domain_id}")
    assert removed.status_code == 204

    add_events = events(tenant=tenant_a, action="identity.domain_added")
    remove_events = events(tenant=tenant_a, action="identity.domain_removed")
    assert len(add_events) == 1
    assert add_events[0].after == {"domain": "acme.example"}
    assert len(remove_events) == 1
    assert remove_events[0].before == {"domain": "acme.example"}


# --- the row itself ----------------------------------------------------------


def test_audit_rows_cannot_be_updated_or_deleted(tenant_a, make_user):
    user = make_user("actor@acme.example")
    event = AuditEvent.objects.create(
        tenant=tenant_a,
        actor=user,
        actor_label=user.email,
        action="policy.changed",
        target_type="DataPolicy",
        target_id=str(tenant_a.policy.pk),
    )

    event.action = "x"
    with pytest.raises(Immutable):
        event.save()

    with pytest.raises(Immutable):
        event.delete()


def test_secret_shaped_fields_are_masked(tenant_a, make_user, rf):
    user = make_user("actor@acme.example")
    request = rf.post("/")
    request.user = user
    request.tenant = tenant_a

    event = record(request, "policy.changed", "DataPolicy", after={"api_key": "abc", "label": "l"})

    assert event.after == {"api_key": "***", "label": "l"}


# --- who may read it ---------------------------------------------------------


def test_a_plain_member_cannot_read_the_trail(client, tenant_a, admin, member):
    """403, not 404: the caller already knows this tenant exists -- they are a
    member of it -- so refusing the role rather than the tenant leaks nothing.
    `IsTenantAdmin` behaves the same way everywhere else it gates a surface
    (see `test_identity_console.py::test_a_member_cannot_read_the_queue`); 404
    is reserved for a caller with no membership at all (invariant 3)."""
    AuditEvent.objects.create(
        tenant=tenant_a,
        actor_label="someone@acme.example",
        action="policy.changed",
        target_type="DataPolicy",
    )
    client.force_login(member)

    response = client.get(AUDIT)

    assert response.status_code == 403


def test_the_trail_is_tenant_scoped(client, tenant_a, tenant_b, admin):
    AuditEvent.objects.create(
        tenant=tenant_b,
        actor_label="intruder@globex.example",
        action="policy.changed",
        target_type="DataPolicy",
    )
    AuditEvent.objects.create(
        tenant=tenant_a,
        actor_label="owner@acme.example",
        action="policy.changed",
        target_type="DataPolicy",
    )

    body = client.get(AUDIT).json()

    assert len(body["events"]) == 1
    assert body["events"][0]["actor"] == "owner@acme.example"


def test_pagination_walks_newest_first(client, tenant_a, admin):
    for index in range(3):
        AuditEvent.objects.create(
            tenant=tenant_a,
            actor_label="owner@acme.example",
            action="policy.changed",
            target_type="DataPolicy",
            target_id=str(index),
        )

    first_page = client.get(f"{AUDIT}?limit=2").json()
    assert len(first_page["events"]) == 2
    assert first_page["events"][0]["target_id"] == "2"
    assert first_page["next_before"] is not None

    second_page = client.get(f"{AUDIT}?limit=2&before={first_page['next_before']}").json()
    assert [row["target_id"] for row in second_page["events"]] == ["0"]
    assert second_page["next_before"] is None


# --- maintenance guards --------------------------------------------------------


_INSTRUMENTED = {
    tenants_views: ("PolicyView", "InviteMemberView"),
    onboarding_views: ("KeyView",),
    identity_views: ("ConfirmView", "UnlinkView", "DomainListView", "DomainDetailView"),
}


def test_every_privileged_view_calls_record():
    """A source-scan guard: adding a privileged write without an event must
    fail here, not ship quietly."""
    for module, names in _INSTRUMENTED.items():
        for name in names:
            source = inspect.getsource(getattr(module, name))
            assert "record(" in source, f"{module.__name__}.{name} never calls record()"


def test_no_code_updates_audit_rows():
    """`AuditEvent.objects.filter(...).update(...)` or `.delete()` would bypass
    the append-only guard on `save`/`delete`, which only protects instance
    methods. This is the other half of that guarantee."""
    pattern = re.compile(r"AuditEvent\.objects\.filter\([^)]*\)\.(update|delete)\(")
    backend = Path(__file__).resolve().parent.parent

    offenders = []
    for path in backend.rglob("*.py"):
        if "/tests/" in str(path) or "/migrations/" in str(path):
            continue
        if pattern.search(path.read_text()):
            offenders.append(str(path))

    assert offenders == []


def test_retention_days_are_not_masked_but_keys_still_are():
    """The old bare-"raw" rule masked raw_event_retention_days -- a number a
    reviewer needs to see -- while "key" already covers every raw_key field."""
    from audit.record import MASK, _scrub_value

    assert _scrub_value("raw_event_retention_days", 90) == 90
    assert _scrub_value("api_raw_key", "al_abc123") == MASK
