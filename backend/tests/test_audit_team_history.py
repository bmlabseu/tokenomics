"""Audit: is team enrollment resolved as of the fact, or as of now?

A developer moves from Team A to Team B in March. February spend must still be
Team A's. Everything here fails if the lookup is "the team they are on today".
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from identity import teams
from identity.models import TeamUser, User
from identity.tasks import ENROLLMENT_COLUMNS, OPEN_ENROLLMENT_END, mirror_enrollments
from tenants.models import Team

pytestmark = pytest.mark.django_db

MARCH = datetime(2026, 3, 1, tzinfo=UTC)
FEBRUARY = datetime(2026, 2, 14, tzinfo=UTC)


@pytest.fixture
def moved(tenant_a):
    """One person, on Alpha from January and on Beta from March."""
    user = User.objects.create(tenant=tenant_a, primary_email="victor@acme.example")
    alpha = Team.objects.create(tenant=tenant_a, external_id="alpha", name="Alpha")
    beta = Team.objects.create(tenant=tenant_a, external_id="beta", name="Beta")

    teams.enroll(user, alpha, valid_from=datetime(2026, 1, 1, tzinfo=UTC))
    teams.enroll(user, beta, valid_from=MARCH)
    return user, alpha, beta


def test_february_spend_stays_on_the_old_team(moved):
    user, alpha, _ = moved
    assert teams.team_at(user, FEBRUARY) == alpha
    assert teams.team_key_at(user, FEBRUARY) == "alpha"


def test_march_spend_lands_on_the_new_team(moved):
    user, _, beta = moved
    assert teams.team_at(user, datetime(2026, 3, 14, tzinfo=UTC)) == beta


def test_the_transition_instant_belongs_to_the_new_team(moved):
    """Half-open [valid_from, valid_to): the boundary must resolve exactly once."""
    user, alpha, beta = moved

    assert teams.team_at(user, MARCH) == beta
    assert teams.team_at(user, MARCH - timedelta(microseconds=1)) == alpha

    covering = [row for row in TeamUser.objects.filter(user=user) if row.covers(MARCH)]
    assert [row.team for row in covering] == [beta]


def test_spend_before_any_enrollment_is_unassigned_not_the_first_team(moved):
    user, _, _ = moved
    assert teams.team_at(user, datetime(2025, 12, 31, tzinfo=UTC)) is None
    assert teams.team_key_at(user, datetime(2025, 12, 31, tzinfo=UTC)) == "__unassigned__"


def test_a_later_move_does_not_restate_the_earlier_period(moved):
    """The regression this table exists to prevent."""
    user, alpha, _ = moved
    before = teams.team_at(user, FEBRUARY)

    gamma = Team.objects.create(tenant=user.tenant, external_id="gamma", name="Gamma")
    teams.enroll(user, gamma, valid_from=datetime(2026, 6, 1, tzinfo=UTC))

    assert teams.team_at(user, FEBRUARY) == before == alpha


def test_enrollments_never_overlap_so_spend_is_never_double_counted(moved):
    user, _, _ = moved
    rows = list(TeamUser.objects.filter(user=user).order_by("valid_from"))

    assert len(rows) == 2
    assert rows[0].valid_to == MARCH == rows[1].valid_from
    assert rows[1].valid_to is None
    for moment in (FEBRUARY, MARCH, MARCH + timedelta(days=400)):
        assert sum(row.covers(moment) for row in rows) == 1


def test_the_batch_form_agrees_with_the_single_lookup(moved, tenant_a):
    user, alpha, beta = moved
    other = User.objects.create(tenant=tenant_a, primary_email="ada@acme.example")
    teams.enroll(other, beta, valid_from=datetime(2026, 1, 1, tzinfo=UTC))

    february = teams.teams_at([user, other], FEBRUARY)
    march = teams.teams_at([user, other], datetime(2026, 3, 14, tzinfo=UTC))

    assert february == {user.pk: alpha, other.pk: beta}
    assert march == {user.pk: beta, other.pk: beta}
    assert february[user.pk] == teams.team_at(user, FEBRUARY)


def test_the_clickhouse_mirror_carries_the_ranges_not_the_current_team(moved):
    """The range join is only as good as what the mirror writes."""
    user, _, _ = moved
    captured = []

    class Recorder:
        def insert(self, table, rows, column_names, database):
            captured.append((table, rows, column_names))

    assert mirror_enrollments(ch=Recorder()) == 2

    table, rows, columns = captured[0]
    assert (table, columns) == ("team_enrollment", ENROLLMENT_COLUMNS)
    by_team = {row[2]: row for row in rows}
    assert by_team["alpha"][4] == MARCH
    assert by_team["beta"][3] == MARCH
    # Open-ended is stored far-future, so the range predicate needs no COALESCE.
    assert by_team["beta"][4] == OPEN_ENROLLMENT_END
    assert all(str(user.pk) == row[1] for row in rows)
