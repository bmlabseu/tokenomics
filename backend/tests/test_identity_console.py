"""The identity console over HTTP.

The ladder has always been able to say "I could not place this, and here is
what I saw". Nothing could act on that. These are the endpoints that close the
loop, so the claims worth defending are: that confirming actually reaches the
table the writer reads, that it can be undone, and that none of it crosses a
tenant boundary.
"""

from __future__ import annotations

import pytest

from accounts.models import Role
from identity import api
from identity.models import Account, Method, UnresolvedIdentity, User, UserAccount, VerifiedDomain
from tenants.models import Developer, DeveloperIdentity

pytestmark = pytest.mark.django_db

UNRESOLVED = "/api/v1/orgs/acme/identity/unresolved"
DOMAINS = "/api/v1/orgs/acme/identity/domains"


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
    return user


def person(tenant, name="Ada", email="ada@acme.example") -> User:
    developer = Developer.objects.create(tenant=tenant, display_name=name)
    return User.objects.create(tenant=tenant, name=name, primary_email=email, developer=developer)


def stranded(tenant, value="ada@contractor.example", proposed=None) -> UnresolvedIdentity:
    """An account the ladder saw, could not place, and had an opinion about."""
    account = api.ensure_account(tenant, kind=Account.Kind.EMAIL, value=value, source="otlp")
    return UnresolvedIdentity.objects.create(
        account=account,
        evidence={"tried": ["exact_email", "local_part"], "domain_verified": False},
        proposed_user=proposed,
        proposed_method=Method.LOCAL_PART if proposed else "",
        proposed_confidence=0.4 if proposed else None,
    )


# --- the queue --------------------------------------------------------------


def test_the_queue_shows_what_the_ladder_could_not_place(client, tenant_a, admin):
    stranded(tenant_a)

    body = client.get(UNRESOLVED).json()

    assert body["total"] == 1
    row = body["results"][0]
    assert row["value"] == "ada@contractor.example"
    assert row["kind"] == Account.Kind.EMAIL


def test_the_evidence_travels_with_the_row(client, tenant_a, admin):
    """A verdict without the evidence asks the reader to rubber-stamp it."""
    stranded(tenant_a)

    row = client.get(UNRESOLVED).json()["results"][0]

    assert row["evidence"]["tried"] == ["exact_email", "local_part"]


def test_a_proposal_carries_the_rungs_own_confidence(client, tenant_a, admin):
    ada = person(tenant_a)
    stranded(tenant_a, proposed=ada)

    proposal = client.get(UNRESOLVED).json()["results"][0]["proposal"]

    assert proposal["user"]["primary_email"] == "ada@acme.example"
    assert proposal["method"] == Method.LOCAL_PART
    assert proposal["confidence"] == 0.4


def test_no_proposal_is_reported_as_none_rather_than_omitted(client, tenant_a, admin):
    """Absent and null read differently to a client; only one of them is true."""
    stranded(tenant_a)

    assert client.get(UNRESOLVED).json()["results"][0]["proposal"] is None


def test_the_total_is_the_queue_and_not_the_page(client, tenant_a, admin, monkeypatch):
    """A full page must not read as the whole of the problem."""
    from identity import views

    monkeypatch.setattr(views, "PAGE", 1)
    stranded(tenant_a, value="one@contractor.example")
    stranded(tenant_a, value="two@contractor.example")

    body = client.get(UNRESOLVED).json()

    assert len(body["results"]) == 1
    assert body["total"] == 2


# --- confirming -------------------------------------------------------------


def test_confirming_reaches_the_table_the_writer_reads(client, tenant_a, admin):
    """The claim this endpoint exists for.

    A link the console makes and a link the ladder makes have to be the same
    kind of row, or spend keeps landing in `__unassigned__` while the console
    says the person is resolved.
    """
    ada = person(tenant_a)
    row = stranded(tenant_a, proposed=ada)

    response = client.post(
        f"{UNRESOLVED}/{row.account_id}/confirm", content_type="application/json"
    )

    assert response.status_code == 200
    assert DeveloperIdentity.objects.filter(
        tenant=tenant_a, value="ada@contractor.example", confirmed=True
    ).exists()


def test_confirming_clears_the_row_from_the_queue(client, tenant_a, admin):
    ada = person(tenant_a)
    row = stranded(tenant_a, proposed=ada)

    client.post(f"{UNRESOLVED}/{row.account_id}/confirm", content_type="application/json")

    assert client.get(UNRESOLVED).json()["total"] == 0


def test_the_admin_can_overrule_the_proposal(client, tenant_a, admin):
    """The proposal is a guess; the admin is the only party who can know it is wrong."""
    guessed = person(tenant_a, name="Ada", email="ada@acme.example")
    actual = person(tenant_a, name="Grace", email="grace@acme.example")
    row = stranded(tenant_a, proposed=guessed)

    response = client.post(
        f"{UNRESOLVED}/{row.account_id}/confirm",
        data={"user_id": actual.pk},
        content_type="application/json",
    )

    assert response.json()["user"]["name"] == "Grace"
    assert UserAccount.objects.get(account_id=row.account_id).user_id == actual.pk


def test_a_confirmed_link_is_manual_so_no_later_rung_overrides_it(client, tenant_a, admin):
    ada = person(tenant_a)
    row = stranded(tenant_a, proposed=ada)

    body = client.post(
        f"{UNRESOLVED}/{row.account_id}/confirm", content_type="application/json"
    ).json()

    assert body["method"] == Method.MANUAL
    assert body["confirmed"] is True


def test_confirming_nothing_is_a_400_and_not_a_500(client, tenant_a, admin):
    """No proposal and no choice is a caller mistake they can fix."""
    row = stranded(tenant_a)

    response = client.post(
        f"{UNRESOLVED}/{row.account_id}/confirm", content_type="application/json"
    )

    assert response.status_code == 400


def test_confirming_against_a_conflicting_strong_link_is_a_409(client, tenant_a, admin):
    """An account a commit pair already placed on someone else must not be
    silently reassigned to whoever the admin names -- and the queue row must
    survive so the conflict stays visible."""
    kept = person(tenant_a, name="Alice", email="alice@acme.example")
    rejected = person(tenant_a, name="Bob", email="bob@acme.example")
    account = api.ensure_account(tenant_a, kind=Account.Kind.EMAIL, value="dev@acme.corp")
    api.link(account, kept, Method.VCS_COMMIT_PAIR)
    row = UnresolvedIdentity.objects.create(account=account)

    response = client.post(
        f"{UNRESOLVED}/{row.account_id}/confirm",
        data={"user_id": rejected.pk},
        content_type="application/json",
    )

    assert response.status_code == 409
    body = response.json()
    assert body["kept_user_id"] == kept.pk
    assert body["rejected_user_id"] == rejected.pk
    assert UserAccount.objects.get(account_id=row.account_id).user_id == kept.pk
    assert UnresolvedIdentity.objects.filter(account_id=row.account_id).exists()


def test_a_user_from_another_tenant_cannot_be_named(client, tenant_a, tenant_b, admin):
    """An unscoped lookup here would attach our account to their person."""
    outsider = person(tenant_b, name="Outsider", email="out@globex.example")
    row = stranded(tenant_a)

    response = client.post(
        f"{UNRESOLVED}/{row.account_id}/confirm",
        data={"user_id": outsider.pk},
        content_type="application/json",
    )

    assert response.status_code == 404
    assert not UserAccount.objects.filter(account_id=row.account_id).exists()


# --- undoing ----------------------------------------------------------------


def test_a_link_can_be_split_back_out(client, tenant_a, admin):
    """Confirming is only safe to do because this exists."""
    ada = person(tenant_a)
    row = stranded(tenant_a, proposed=ada)
    client.post(f"{UNRESOLVED}/{row.account_id}/confirm", content_type="application/json")

    response = client.delete(f"/api/v1/orgs/acme/identity/accounts/{row.account_id}/link")

    assert response.status_code == 204
    assert not UserAccount.objects.filter(account_id=row.account_id).exists()


def test_unlinking_retracts_the_projection_too(client, tenant_a, admin):
    """The row the writer reads outlives the link otherwise, and the person
    stays resolved at ingest while the console says they are not."""
    ada = person(tenant_a)
    row = stranded(tenant_a, proposed=ada)
    client.post(f"{UNRESOLVED}/{row.account_id}/confirm", content_type="application/json")

    client.delete(f"/api/v1/orgs/acme/identity/accounts/{row.account_id}/link")

    assert not DeveloperIdentity.objects.filter(
        tenant=tenant_a, value="ada@contractor.example"
    ).exists()


def test_unlinking_something_that_was_never_linked_is_a_404(client, tenant_a, admin):
    row = stranded(tenant_a)

    response = client.delete(f"/api/v1/orgs/acme/identity/accounts/{row.account_id}/link")

    assert response.status_code == 404


# --- verified domains -------------------------------------------------------


def test_a_domain_starts_unverified_and_says_so(client, tenant_a, admin):
    """Adding is not proving. The local-part rung reads only verified rows, so
    an added-but-unverified domain must not read as though it changed anything."""
    response = client.post(
        DOMAINS, data={"domain": "Acme.example"}, content_type="application/json"
    )

    assert response.status_code == 201
    assert response.json()["is_verified"] is False
    assert response.json()["verified_at"] is None


def test_a_domain_is_stored_folded_and_without_its_at(client, tenant_a, admin):
    """`@Acme.example` and `acme.example` are one domain; two rows would let the
    ladder match on one spelling and not the other."""
    client.post(DOMAINS, data={"domain": "@Acme.example"}, content_type="application/json")

    assert VerifiedDomain.objects.get(tenant=tenant_a).domain == "acme.example"


def test_adding_the_same_domain_twice_is_not_an_error(client, tenant_a, admin):
    client.post(DOMAINS, data={"domain": "acme.example"}, content_type="application/json")
    again = client.post(DOMAINS, data={"domain": "acme.example"}, content_type="application/json")

    assert again.status_code == 200
    assert VerifiedDomain.objects.filter(tenant=tenant_a).count() == 1


def test_a_domain_can_be_removed(client, tenant_a, admin):
    row = VerifiedDomain.objects.create(tenant=tenant_a, domain="acme.example")

    response = client.delete(f"{DOMAINS}/{row.pk}")

    assert response.status_code == 204
    assert not VerifiedDomain.objects.filter(pk=row.pk).exists()


def test_another_tenants_domain_cannot_be_removed(client, tenant_a, tenant_b, admin):
    theirs = VerifiedDomain.objects.create(tenant=tenant_b, domain="globex.example")

    response = client.delete(f"{DOMAINS}/{theirs.pk}")

    assert response.status_code == 404
    assert VerifiedDomain.objects.filter(pk=theirs.pk).exists()


# --- who may use it ---------------------------------------------------------


def test_a_member_cannot_read_the_queue(client, tenant_a, member):
    """It is a list of email addresses with the organisation's guesses attached."""
    client.force_login(member)

    assert client.get(UNRESOLVED).status_code == 403


def test_a_member_cannot_confirm(client, tenant_a, member):
    ada = person(tenant_a)
    row = stranded(tenant_a, proposed=ada)
    client.force_login(member)

    response = client.post(
        f"{UNRESOLVED}/{row.account_id}/confirm", content_type="application/json"
    )

    assert response.status_code == 403
    assert not UserAccount.objects.filter(account_id=row.account_id).exists()
