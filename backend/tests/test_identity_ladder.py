"""The resolution ladder, against provider-shaped fixtures."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from identity import api, resolution
from identity.models import (
    Account,
    Method,
    UnresolvedIdentity,
    User,
    UserAccount,
    VerifiedDomain,
)
from vcs.providers import github
from vcs.providers.base import ExternalIdentity

pytestmark = pytest.mark.django_db

VERIFIED_AT = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def tenant(make_tenant):
    return make_tenant("acme")


# `/pulls/{n}/commits`: the git author email and the login GitHub resolved it to.
PR_COMMITS = [
    {
        "sha": "a" * 40,
        "commit": {"author": {"name": "Victor Brinkhorst", "email": "Victor@Acme.Example"}},
        "author": {"login": "vbrink", "id": 42, "type": "User"},
    },
    {
        "sha": "b" * 40,
        "commit": {"author": {"name": "Victor Brinkhorst", "email": "victor@acme.example"}},
        "author": {"login": "vbrink", "id": 42, "type": "User"},
    },
    {
        "sha": "c" * 40,
        "commit": {
            "author": {
                "name": "dependabot[bot]",
                "email": "49699333+dependabot[bot]@users.noreply.github.com",
            }
        },
        "author": {"login": "dependabot[bot]", "id": 1, "type": "Bot"},
    },
    {
        # A commit whose author GitHub could not resolve: no login, no pair.
        "sha": "d" * 40,
        "commit": {"author": {"name": "Ghost", "email": "ghost@elsewhere.example"}},
        "author": None,
    },
]

SAML_NODES = [
    {
        "samlIdentity": {"nameId": "robert@acme.example"},
        "user": {"login": "rgrind", "name": "Robert"},
    },
    {"samlIdentity": {"nameId": "S-1-5-21-opaque"}, "user": {"login": "opaque", "name": ""}},
]


# ---------------------------------------------------------------------------
# Rung 1: VCS commit-author pairing
# ---------------------------------------------------------------------------


def test_commit_pairs_are_harvested_from_the_payload():
    pairs = github.extract_commit_pairs(PR_COMMITS)

    assert {(p.email, p.login) for p in pairs} == {
        ("victor@acme.example", "vbrink"),
        ("49699333+dependabot[bot]@users.noreply.github.com", "dependabot[bot]"),
    }


def test_pairing_gives_one_person_two_accounts(tenant):
    github.convert_commit_pairs(tenant, github.extract_commit_pairs(PR_COMMITS), connection_id=7)

    user = api.user_for_email(tenant, "victor@acme.example")
    assert user is not None
    assert api.user_for_login(tenant, "vbrink") == user
    assert UserAccount.objects.filter(user=user).count() == 2
    assert UserAccount.objects.filter(user=user, method=Method.VCS_COMMIT_PAIR).count() == 2


def test_pairing_is_idempotent(tenant):
    pairs = github.extract_commit_pairs(PR_COMMITS)
    github.convert_commit_pairs(tenant, pairs, connection_id=7)
    github.convert_commit_pairs(tenant, pairs, connection_id=7)

    assert User.objects.filter(tenant=tenant).count() == 1
    assert UserAccount.objects.count() == 2


def test_a_bot_pair_gets_accounts_and_no_person(tenant):
    github.convert_commit_pairs(tenant, github.extract_commit_pairs(PR_COMMITS), connection_id=7)

    bot = api.find_account(tenant, Account.Kind.VCS_LOGIN, "dependabot[bot]", source="github")
    assert bot is not None and bot.is_bot is True
    assert api.user_for_login(tenant, "dependabot[bot]") is None
    assert User.objects.filter(tenant=tenant).count() == 1


def test_a_later_email_resolves_through_the_recorded_pair(tenant):
    """The peer resolved first; the ladder must find it, not invent a person."""
    github.convert_commit_pairs(tenant, github.extract_commit_pairs(PR_COMMITS), connection_id=7)
    user = api.user_for_login(tenant, "vbrink")

    account = resolution.ensure_account(
        tenant,
        kind=Account.Kind.EMAIL,
        value="victor@acme.example",
        user_name="vbrink",
        pair_method=Method.VCS_COMMIT_PAIR,
    )
    resolution.unlink(account)
    assert resolution.resolve(account).user_id == user.pk


# ---------------------------------------------------------------------------
# Rung 2: SAML external identities
# ---------------------------------------------------------------------------


def test_saml_identities_are_extracted_and_placed(tenant):
    entries = github.extract_saml_identities(SAML_NODES)
    assert [e.login for e in entries] == ["rgrind", "opaque"]

    placed = github.convert_saml_identities(tenant, entries, connection_id=7)

    assert placed == 1
    user = api.user_for_email(tenant, "robert@acme.example")
    assert api.user_for_login(tenant, "rgrind") == user
    assert UserAccount.objects.get(account__value="rgrind").method == Method.SAML_EXTERNAL


def test_an_opaque_saml_subject_is_left_alone(tenant):
    github.convert_saml_identities(
        tenant, [ExternalIdentity("S-1-5-21", "opaque")], connection_id=7
    )

    assert api.user_for_login(tenant, "opaque") is None


# ---------------------------------------------------------------------------
# Rung 3: exact email
# ---------------------------------------------------------------------------


def test_exact_email_matches_case_insensitively(tenant):
    user = User.objects.create(tenant=tenant, primary_email="victor@acme.example")
    account = resolution.ensure_account(
        tenant, kind=Account.Kind.EMAIL, value="VICTOR@ACME.EXAMPLE"
    )

    row = resolution.resolve(account)

    assert row.user_id == user.pk
    assert row.method == Method.EXACT_EMAIL


# ---------------------------------------------------------------------------
# Rung 4: noreply decoding
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "address,expected",
    [
        ("12345+octocat@users.noreply.github.com", "octocat"),
        ("octocat@users.noreply.github.com", "octocat"),
        ("victor@acme.example", None),
        ("12345+octocat@example.com", None),
    ],
)
def test_noreply_decoding(address, expected):
    assert resolution.decode_noreply(address) == expected


def test_a_noreply_address_resolves_to_the_login_behind_it(tenant):
    github.convert_commit_pairs(tenant, github.extract_commit_pairs(PR_COMMITS), connection_id=7)
    user = api.user_for_login(tenant, "vbrink")

    account = resolution.ensure_account(
        tenant, kind=Account.Kind.EMAIL, value="99+vbrink@users.noreply.github.com"
    )
    row = resolution.resolve(account)

    assert row.user_id == user.pk
    assert row.method == Method.NOREPLY


# ---------------------------------------------------------------------------
# Rung 5: local part -- proposes, never confirms
# ---------------------------------------------------------------------------


def test_local_part_proposes_but_does_not_link(tenant):
    for domain in ("acme.example", "acme.corp"):
        VerifiedDomain.objects.create(tenant=tenant, domain=domain, verified_at=VERIFIED_AT)
    user = User.objects.create(tenant=tenant, primary_email="victor@acme.example")

    account = resolution.ensure_account(tenant, kind=Account.Kind.EMAIL, value="victor@acme.corp")

    assert resolution.resolve(account) is None
    assert not UserAccount.objects.filter(account=account).exists()
    unresolved = UnresolvedIdentity.objects.get(account=account)
    assert unresolved.proposed_user_id == user.pk
    assert unresolved.proposed_method == Method.LOCAL_PART


def test_local_part_is_not_tried_on_an_unverified_domain(tenant):
    User.objects.create(tenant=tenant, primary_email="victor@acme.example")
    account = resolution.ensure_account(
        tenant, kind=Account.Kind.EMAIL, value="victor@elsewhere.example"
    )

    assert resolution.resolve(account) is None
    assert UnresolvedIdentity.objects.get(account=account).proposed_user_id is None


def test_an_unresolved_identity_counts_but_is_never_merged(tenant):
    account = resolution.ensure_account(
        tenant, kind=Account.Kind.EMAIL, value="who@nowhere.example"
    )

    assert resolution.resolve(account) is None
    unresolved = UnresolvedIdentity.objects.get(account=account)
    assert unresolved.evidence["value"] == "who@nowhere.example"
    assert api.user_for_email(tenant, "who@nowhere.example") is None
    assert api.team_key_for(None, None) == api.UNASSIGNED


def test_confirming_a_proposal_is_the_only_thing_that_merges(tenant):
    for domain in ("acme.example", "acme.corp"):
        VerifiedDomain.objects.create(tenant=tenant, domain=domain, verified_at=VERIFIED_AT)
    user = User.objects.create(tenant=tenant, primary_email="victor@acme.example")
    account = resolution.ensure_account(tenant, kind=Account.Kind.EMAIL, value="victor@acme.corp")

    assert resolution.resolve(account) is None
    unresolved = UnresolvedIdentity.objects.get(account=account)
    assert unresolved.proposed_user_id == user.pk

    row = resolution.confirm(unresolved)

    assert row.user_id == user.pk
    assert row.confirmed is True
    assert not UnresolvedIdentity.objects.filter(account=account).exists()


def test_splitting_is_always_possible(tenant):
    github.convert_commit_pairs(tenant, github.extract_commit_pairs(PR_COMMITS), connection_id=7)
    account = api.find_account(tenant, Account.Kind.EMAIL, "victor@acme.example")

    resolution.unlink(account)

    assert api.user_for_email(tenant, "victor@acme.example") is None
    assert User.objects.filter(tenant=tenant).count() == 1


def test_confirming_against_a_conflicting_strong_link_is_refused(tenant):
    """MANUAL and VCS_COMMIT_PAIR share confidence 1.0. Confirming an account
    that a commit pair already placed on someone else must not answer with
    that someone else's link, and must not throw away the queue row."""
    alice = User.objects.create(tenant=tenant, primary_email="alice@acme.example")
    bob = User.objects.create(tenant=tenant, primary_email="bob@acme.example")
    account = resolution.ensure_account(tenant, kind=Account.Kind.EMAIL, value="dev@acme.corp")
    resolution.link(account, alice, Method.VCS_COMMIT_PAIR)
    unresolved = UnresolvedIdentity.objects.create(account=account)

    with pytest.raises(resolution.LinkConflict) as excinfo:
        resolution.confirm(unresolved, bob)

    assert excinfo.value.kept_user_id == alice.pk
    assert UserAccount.objects.get(account=account).user_id == alice.pk
    # The evidence must survive the raise -- it is what the console shows the
    # admin to explain why the confirm was refused.
    row = UnresolvedIdentity.objects.get(account=account)
    assert row.evidence["conflict"] == {
        "kept_user": alice.pk,
        "rejected_user": bob.pk,
        "rejected_method": Method.MANUAL,
    }


@pytest.mark.django_db(transaction=True)
def test_concurrent_resolutions_of_one_account_do_not_downgrade_the_link(make_tenant):
    """Two workers resolve the same account at once; the stronger rung must win
    regardless of interleaving."""
    import threading

    from django.db import connection

    tenant = make_tenant("acme-concurrent")
    user = User.objects.create(tenant=tenant, primary_email="victor@acme.example")
    account = resolution.ensure_account(
        tenant, kind=Account.Kind.EMAIL, value="victor@acme.example"
    )

    errors = []

    def worker(method):
        try:
            resolution.link(account, user, method)
        except Exception as exc:  # surfaced via the assertion below
            errors.append(exc)
        finally:
            connection.close()

    threads = [
        threading.Thread(target=worker, args=(m,))
        for m in (Method.LOCAL_PART, Method.VCS_COMMIT_PAIR, Method.LOCAL_PART)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert UserAccount.objects.get(account=account).method == Method.VCS_COMMIT_PAIR
