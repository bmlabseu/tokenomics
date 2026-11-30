"""Team membership resolved as of a timestamp, not as of now.

A developer who moves team in March must keep February's spend on February's
team. Every lookup here takes the fact's timestamp.
"""

from __future__ import annotations

from datetime import datetime

from django.db import transaction
from django.db.models import Q

from identity.models import TeamUser, User
from tenants.models import Team

UNASSIGNED_TEAM = "__unassigned__"


@transaction.atomic
def enroll(
    user: User, team: Team, *, valid_from: datetime, valid_to: datetime | None = None
) -> TeamUser:
    """Move a person onto a team from `valid_from`, closing whatever preceded it.

    Overlapping enrollments would double-count the same spend, so an earlier
    open row is closed rather than left running.
    """
    # Close any earlier enrollment still running at this instant.
    earlier = TeamUser.objects.filter(user=user, valid_from__lt=valid_from).filter(
        Q(valid_to__isnull=True) | Q(valid_to__gt=valid_from)
    )
    for row in earlier:
        row.valid_to = valid_from
        row.save(update_fields=["valid_to"])

    # A retroactive enrollment must not delete the history after it. Clamp this
    # row to the next one instead -- deleting would erase a later move, and the
    # ReplacingMergeTree mirror cannot propagate a delete anyway, so the stale
    # range would survive in ClickHouse forever.
    following = (
        TeamUser.objects.filter(user=user, valid_from__gt=valid_from).order_by("valid_from").first()
    )
    if following is not None and (valid_to is None or valid_to > following.valid_from):
        valid_to = following.valid_from

    enrollment, _ = TeamUser.objects.update_or_create(
        user=user,
        valid_from=valid_from,
        defaults={"team": team, "valid_to": valid_to},
    )
    return enrollment


def team_at(user: User, when: datetime) -> Team | None:
    row = (
        TeamUser.objects.filter(user=user, valid_from__lte=when)
        .filter(Q(valid_to__isnull=True) | Q(valid_to__gt=when))
        .select_related("team")
        .order_by("-valid_from")
        .first()
    )
    return row.team if row else None


def teams_at(users, when: datetime) -> dict[int, Team]:
    """Batch form of `team_at`, for mirroring and rollups."""
    user_ids = [user.pk if isinstance(user, User) else int(user) for user in users]
    rows = (
        TeamUser.objects.filter(user_id__in=user_ids, valid_from__lte=when)
        .filter(Q(valid_to__isnull=True) | Q(valid_to__gt=when))
        .select_related("team")
        .order_by("user_id", "valid_from")
    )
    # Ordered ascending, so the last write per user is the latest enrollment
    # still covering `when`.
    return {row.user_id: row.team for row in rows}


def team_key_at(user: User, when: datetime) -> str:
    team = team_at(user, when)
    return team.external_id if team else UNASSIGNED_TEAM


__all__ = ["UNASSIGNED_TEAM", "enroll", "team_at", "team_key_at", "teams_at"]
