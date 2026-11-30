"""The identity spine: the shape of the tables, and what that shape guarantees."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from django.db import IntegrityError, transaction

from identity import bots, didgen, teams
from identity.models import Account, Method, TeamUser, User, UserAccount
from identity.resolution import ensure_account, link
from tenants.models import Team

pytestmark = pytest.mark.django_db


@pytest.fixture
def tenant(make_tenant):
    return make_tenant("acme")


def make_user(tenant, email: str, name: str = "") -> User:
    return User.objects.create(tenant=tenant, primary_email=email, name=name)


# ---------------------------------------------------------------------------
# Deterministic domain ids
# ---------------------------------------------------------------------------


def test_domain_id_is_stable_and_parses_back():
    value = didgen.domain_id("github", "GithubPullRequest", 3, "github.com/acme/api", 42)

    assert value == "github:GithubPullRequest:3:github.com/acme/api:42"
    assert didgen.parse(value) == (
        "github",
        "GithubPullRequest",
        "3",
        ["github.com/acme/api", "42"],
    )


def test_domain_id_escapes_a_separator_in_the_pk():
    """A colon inside a pk would otherwise make the id ambiguous to parse."""
    value = didgen.domain_id("github", "Branch", 1, "feature:x")

    assert didgen.parse(value)[3] == ["feature:x"]


def test_domain_id_refuses_an_empty_component():
    with pytest.raises(ValueError):
        didgen.domain_id("github", "GithubPullRequest", 1, "")


def test_the_same_entity_twice_is_one_account(tenant):
    """Idempotent ingestion by construction: the id is derived, not allocated."""
    first = ensure_account(tenant, kind=Account.Kind.VCS_LOGIN, value="octocat", source="github")
    second = ensure_account(tenant, kind=Account.Kind.VCS_LOGIN, value="octocat", source="github")

    assert first.pk == second.pk
    assert first.domain_id == second.domain_id
    assert Account.objects.filter(tenant=tenant).count() == 1


# ---------------------------------------------------------------------------
# The join
# ---------------------------------------------------------------------------


def test_useraccount_primary_key_is_the_account(tenant):
    """Resolution is a function, not a graph: one account, at most one person."""
    assert UserAccount._meta.pk.name == "account"

    account = ensure_account(tenant, kind=Account.Kind.EMAIL, value="victor@acme.example")
    one = make_user(tenant, "victor@acme.example")
    two = make_user(tenant, "other@acme.example")

    link(account, one, Method.MANUAL, confirmed=True)
    with pytest.raises(IntegrityError), transaction.atomic():
        UserAccount.objects.create(
            account=account, user=two, method=Method.EXACT_EMAIL, confidence=0.85
        )

    assert UserAccount.objects.filter(account=account).count() == 1


def test_a_weaker_rung_never_overrides_an_existing_link(tenant):
    account = ensure_account(tenant, kind=Account.Kind.EMAIL, value="victor@acme.example")
    strong = make_user(tenant, "victor@acme.example")
    other = make_user(tenant, "someone@acme.example")

    link(account, strong, Method.VCS_COMMIT_PAIR)
    link(account, other, Method.LOCAL_PART)

    assert UserAccount.objects.get(account=account).user_id == strong.pk


def test_case_differences_do_not_create_two_people(tenant):
    first = ensure_account(tenant, kind=Account.Kind.EMAIL, value="Victor@Acme.Example")
    second = ensure_account(tenant, kind=Account.Kind.EMAIL, value="victor@acme.example")

    assert first.pk == second.pk
    assert Account.objects.filter(tenant=tenant, kind=Account.Kind.EMAIL).count() == 1


def test_two_tenants_may_hold_the_same_address(make_tenant):
    acme = make_tenant("acme")
    globex = make_tenant("globex")

    ensure_account(acme, kind=Account.Kind.EMAIL, value="victor@example.com")
    ensure_account(globex, kind=Account.Kind.EMAIL, value="victor@example.com")

    assert Account.objects.count() == 2


# ---------------------------------------------------------------------------
# Bots
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "login,email,api_type",
    [
        ("github-actions[bot]", "", ""),
        ("dependabot[bot]", "", ""),
        ("dependabot", "", ""),
        ("renovate", "", ""),
        ("some-bot", "", ""),
        ("", "49699333+dependabot[bot]@users.noreply.github.com", ""),
        ("", "noreply@anthropic.com", ""),
        ("mystery", "", "Bot"),
    ],
)
def test_machines_are_classified_as_bots(login, email, api_type):
    assert bots.classify(login=login, email=email, api_type=api_type) is True


@pytest.mark.parametrize(
    "login,email",
    [
        ("octocat", "victor@acme.example"),
        ("robert", "robert@acme.example"),
        ("", "1234+octocat@users.noreply.github.com"),
    ],
)
def test_people_are_not_classified_as_bots(login, email):
    assert bots.classify(login=login, email=email) is False


def test_a_bot_account_is_stored_but_never_becomes_a_person(tenant):
    account = ensure_account(
        tenant, kind=Account.Kind.VCS_LOGIN, value="github-actions[bot]", source="github"
    )

    assert account.is_bot is True
    assert not UserAccount.objects.filter(account=account).exists()


# ---------------------------------------------------------------------------
# Date-ranged team enrollment
# ---------------------------------------------------------------------------


def dt(month: int, day: int = 1) -> datetime:
    return datetime(2026, month, day, tzinfo=UTC)


def test_february_spend_stays_with_februarys_team_after_a_march_move(tenant):
    """The whole point of the date range. Resolving as of now restates history."""
    user = make_user(tenant, "victor@acme.example")
    platform = Team.objects.create(tenant=tenant, external_id="platform", name="Platform")
    payments = Team.objects.create(tenant=tenant, external_id="payments", name="Payments")

    teams.enroll(user, platform, valid_from=dt(1))
    teams.enroll(user, payments, valid_from=dt(3))

    assert teams.team_at(user, dt(2, 14)) == platform
    assert teams.team_at(user, dt(3, 14)) == payments
    assert teams.team_at(user, dt(12)) == payments


def test_a_move_closes_the_previous_enrollment(tenant):
    user = make_user(tenant, "victor@acme.example")
    platform = Team.objects.create(tenant=tenant, external_id="platform", name="Platform")
    payments = Team.objects.create(tenant=tenant, external_id="payments", name="Payments")

    teams.enroll(user, platform, valid_from=dt(1))
    teams.enroll(user, payments, valid_from=dt(3))

    closed = TeamUser.objects.get(user=user, team=platform)
    assert closed.valid_to == dt(3)
    # No instant is covered by two enrollments, or the spend would be doubled.
    assert sum(row.covers(dt(3)) for row in TeamUser.objects.filter(user=user)) == 1


def test_spend_before_any_enrollment_has_no_team(tenant):
    user = make_user(tenant, "victor@acme.example")
    platform = Team.objects.create(tenant=tenant, external_id="platform", name="Platform")
    teams.enroll(user, platform, valid_from=dt(6))

    assert teams.team_at(user, dt(2)) is None
    assert teams.team_key_at(user, dt(2)) == teams.UNASSIGNED_TEAM


def test_teams_at_batches_the_same_answer(tenant):
    platform = Team.objects.create(tenant=tenant, external_id="platform", name="Platform")
    payments = Team.objects.create(tenant=tenant, external_id="payments", name="Payments")
    one = make_user(tenant, "one@acme.example")
    two = make_user(tenant, "two@acme.example")

    teams.enroll(one, platform, valid_from=dt(1))
    teams.enroll(two, platform, valid_from=dt(1))
    teams.enroll(two, payments, valid_from=dt(3))

    assert teams.teams_at([one, two], dt(2)) == {one.pk: platform, two.pk: platform}
    assert teams.teams_at([one, two], dt(4)) == {one.pk: platform, two.pk: payments}
