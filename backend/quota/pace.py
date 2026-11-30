"""Whole-window linear pace, with the guards that keep it honest.

Ported from CodeBurn's `computePace` (`src/quota.ts`) and its Swift twin
(`mac/Sources/CodeBurnMenubar/Data/QuotaPace.swift`) as an idea, not as
code -- see LICENSING.md's CodeBurn section. Deliberately no recent-burst
weighting or smoothing: with only (used, limit, resets_at) to go on, the
average pace over the elapsed window is the only rate this can defend.

Implemented locally rather than imported from `backend/pricing` -- this is
not a pricing concern (nothing here touches a dollar figure), and pricing is
being edited by another agent this wave.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta

# No pace until this fraction of the window has elapsed -- projecting a
# whole week off the first few minutes is noise, not signal.
QUOTA_PACE_MIN_ELAPSED_FRACTION = 0.03

# Windows at or under this length report deficit but no exhaustion ETA: one
# heavy burst on a 5h window reads as "runs out in 40 minutes", then
# recovers, which is a worse claim than saying nothing.
QUOTA_PACE_ETA_MAX_WINDOW_SECONDS = 6 * 3600

# `window_kind` carries no explicit duration on the wire (see
# clickhouse/migrations/0029_quota_snapshot.sql), so pace math needs a
# nominal length per kind. `credits` has none -- a balance is not a
# recurring window, so it never gets a pace at all.
WINDOW_SECONDS = {
    "five_hour": 5 * 3600,
    "weekly": 7 * 24 * 3600,
    "monthly": 30 * 24 * 3600,
}


@dataclass(frozen=True)
class Pace:
    """`expected_fraction` and `used_fraction` are both 0..1; `delta_fraction`
    is `used - expected` (positive = ahead of pace, i.e. burning faster than
    a flat rate would predict)."""

    expected_fraction: float
    delta_fraction: float
    projected_at_reset: float
    exhausts_at: datetime | None

    def as_dict(self) -> dict:
        return {
            "expected_fraction": self.expected_fraction,
            "delta_fraction": self.delta_fraction,
            "projected_at_reset": self.projected_at_reset,
            "exhausts_at": self.exhausts_at.isoformat() if self.exhausts_at else None,
        }


def compute_pace(
    *,
    used: float,
    limit_value: float | None,
    window_kind: str,
    resets_at: datetime | None,
    now: datetime,
) -> Pace | None:
    """Returns `None` -- never a fabricated value -- when the window lacks
    the inputs, has not elapsed enough to say anything, is exhausted (the
    bar already says so), or its reset time is skewed (in the past, or
    further out than one window length)."""
    window_seconds = WINDOW_SECONDS.get(window_kind)
    if window_seconds is None or resets_at is None:
        return None
    if not limit_value or limit_value <= 0:
        return None

    remaining_seconds = (resets_at - now).total_seconds()
    if remaining_seconds <= 0 or remaining_seconds > window_seconds:
        return None

    elapsed_seconds = window_seconds - remaining_seconds
    expected_fraction = elapsed_seconds / window_seconds
    if expected_fraction < QUOTA_PACE_MIN_ELAPSED_FRACTION:
        return None

    used_fraction = used / limit_value
    if not math.isfinite(used_fraction):
        return None
    used_clamped = min(max(used_fraction, 0.0), 1.0)
    if used_clamped >= 1:
        return None

    projected_at_reset = used_clamped / expected_fraction
    exhausts_at = None
    if projected_at_reset > 1 and window_seconds > QUOTA_PACE_ETA_MAX_WINDOW_SECONDS:
        used_per_second = used_clamped / elapsed_seconds
        if used_per_second > 0:
            seconds_to_exhaustion = (1 - used_clamped) / used_per_second
            exhausts_at = now + timedelta(seconds=seconds_to_exhaustion)

    return Pace(
        expected_fraction=expected_fraction,
        delta_fraction=used_clamped - expected_fraction,
        projected_at_reset=projected_at_reset,
        exhausts_at=exhausts_at,
    )
