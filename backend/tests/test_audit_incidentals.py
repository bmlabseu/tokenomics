"""The three incidentals the audit recorded without fixing."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from django.utils import timezone

pytestmark = pytest.mark.django_db


# ---------------------------------------------------------------------------
# Retroactive enrollment must not erase later history
# ---------------------------------------------------------------------------


@pytest.fixture
def person(make_tenant):
    from identity.models import User
    from tenants.models import Team

    tenant = make_tenant("acme")
    return (
        tenant,
        User.objects.create(tenant=tenant, primary_email="dev@acme.example"),
        Team.objects.create(tenant=tenant, external_id="a", name="A"),
        Team.objects.create(tenant=tenant, external_id="b", name="B"),
    )


def test_a_retroactive_enrollment_keeps_the_later_move(person):
    """Enrolling backwards used to delete every row starting after it."""
    from identity import teams
    from identity.models import TeamUser

    _, user, team_a, team_b = person
    march = timezone.now().replace(month=3, day=1, hour=0, minute=0, second=0, microsecond=0)
    january = march.replace(month=1)

    teams.enroll(user, team_b, valid_from=march)
    teams.enroll(user, team_a, valid_from=january)

    rows = TeamUser.objects.filter(user=user).order_by("valid_from")
    assert [r.team_id for r in rows] == [team_a.pk, team_b.pk], (
        "The retroactive enrollment destroyed the March move"
    )


def test_a_retroactive_enrollment_is_clamped_not_overlapping(person):
    """Overlap would double-count the same spend across two teams."""
    from identity import teams
    from identity.models import TeamUser

    _, user, team_a, team_b = person
    march = timezone.now().replace(month=3, day=1, hour=0, minute=0, second=0, microsecond=0)
    january = march.replace(month=1)

    teams.enroll(user, team_b, valid_from=march)
    teams.enroll(user, team_a, valid_from=january)

    first = TeamUser.objects.get(user=user, valid_from=january)
    assert first.valid_to == march


def test_february_still_resolves_to_the_february_team(person):
    from identity import teams

    _, user, team_a, team_b = person
    march = timezone.now().replace(month=3, day=1, hour=0, minute=0, second=0, microsecond=0)

    teams.enroll(user, team_b, valid_from=march)
    teams.enroll(user, team_a, valid_from=march.replace(month=1))

    assert teams.team_at(user, march - timedelta(days=14)) == team_a
    assert teams.team_at(user, march + timedelta(days=1)) == team_b


# ---------------------------------------------------------------------------
# A price edit must be visible to every process, not just the one that wrote it
# ---------------------------------------------------------------------------


def _price(model: str, micros: int):
    from pricing.models import ModelPrice, TokenType

    return ModelPrice.objects.create(
        provider="anthropic",
        model=model,
        token_type=TokenType.INPUT,
        usd_micros_per_million_tokens=micros,
        valid_from=date(2025, 1, 1),
        source="test",
    )


def test_a_price_edit_is_published_not_waited_out():
    """The shared cache is not enumerable, so invalidation versions the key."""
    from pricing import lookup

    _price("test-model-a", 1_000)
    lookup.invalidate()
    assert lookup.price_for("anthropic", "test-model-a", "input", date(2026, 1, 1)) == 1_000

    from pricing.models import ModelPrice

    ModelPrice.objects.filter(model="test-model-a").update(usd_micros_per_million_tokens=2_000)
    lookup.invalidate()

    assert lookup.price_for("anthropic", "test-model-a", "input", date(2026, 1, 1)) == 2_000, (
        "A price edit was not published; other processes would serve the old "
        "figure until CACHE_TTL expired."
    )


def test_invalidate_bumps_the_generation():
    from pricing import lookup

    before = lookup.generation()
    lookup.invalidate()
    assert lookup.generation() > before


# ---------------------------------------------------------------------------
# Dead code stays dead
# ---------------------------------------------------------------------------


def test_the_superseded_window_helpers_are_gone():
    """`_pr_window` and its constants were replaced by per-rule windows."""
    from vcs import matching

    for name in ("_pr_window", "PRE_PR_LOOKBACK", "POST_MERGE_GRACE"):
        assert not hasattr(matching, name), (
            f"{name} is dead: windows now come from AttributionRule.lookback/grace."
        )
