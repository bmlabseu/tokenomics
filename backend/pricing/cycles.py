"""Vendor billing-cycle bounds and pace, ported from the MIT-licensed codeburn
project (`src/plans.ts`'s `computePeriodFromResetDay`, `src/quota.ts`'s
`computePace`) -- see LICENSING.md's CodeBurn entry.

Pure functions only: no ClickHouse, no Django models. `cycle_bounds` answers
"what vendor-billed window is `today` inside, given this plan resets on
`reset_day`" -- not the calendar month, because a plan that resets on the
15th has already rolled over by the 20th. `pace` answers "is this spend on
track to blow through the plan's price before the cycle ends", with the same
honesty guards codeburn's `computePace` uses: a guess dressed up as a number
is worse than admitting there is nothing defensible to say yet.

`pricing.views.VendorPlanUsageView` is the only caller; it maps a
`VendorPlan.provider` to `fact_api_request.tool` (via
`otlp.enrich.PROVIDER_BY_TOOL`, inverted) because the fact table stores no
provider column of its own -- see `recommendations.detectors._provider_of`'s
docstring for the same gap hit from a different angle.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta

# A reset day beyond 28 would not exist in February most years. Clamping to
# 28 -- not "the last valid day of the month" -- means the cycle boundary
# lands on the *same* day-of-month every single cycle, which is what a vendor
# billing cycle actually does (nobody's Claude Max resets on the 28th in
# February and the 31st in March). Ported verbatim from codeburn's
# `clampResetDay`.
MIN_RESET_DAY = 1
MAX_RESET_DAY = 28

# No pace projection before this fraction of the cycle has elapsed --
# projecting a 30-day cycle off its first few hours is noise, not signal.
# Same threshold and same reasoning as codeburn's
# `QUOTA_PACE_MIN_ELAPSED_FRACTION`.
PACE_MIN_ELAPSED_FRACTION = 0.03

# Cycles at or under this length report a pace deficit but no exhaustion ETA.
# A vendor billing cycle is always weeks long in practice, but the guard is
# kept for the same reason codeburn keeps `QUOTA_PACE_ETA_MAX_WINDOW_SECONDS`:
# one burst early in a short window produces a wildly unstable ETA that
# "recovers" a moment later, which reads as more precision than a linear
# model can honestly claim.
PACE_ETA_MAX_WINDOW_SECONDS = 6 * 3600


def clamp_reset_day(reset_day: int | None) -> int:
    """An out-of-range or missing reset day defaults to the 1st, never errors.

    Ported from codeburn's `clampResetDay`. `VendorPlan.reset_day` is already
    constrained 1-28 at the database layer; this clamp exists so `cycle_bounds`
    is safe to call from anywhere, including a caller that has not gone
    through the model (a unit test, a future import path).
    """
    if reset_day is None:
        return MIN_RESET_DAY
    return min(MAX_RESET_DAY, max(MIN_RESET_DAY, reset_day))


def _add_months(year: int, month0: int, delta: int) -> tuple[int, int]:
    """`(year, month0)` shifted by `delta` months, `month0` zero-based.

    Python's `date` has no "add a month" primitive that tolerates a
    zero-based month rolling past 11 or below 0, so this is the local
    equivalent of `new Date(year, month + delta, day)`'s month-overflow
    behaviour in `computePeriodFromResetDay`.
    """
    total = year * 12 + month0 + delta
    return total // 12, total % 12


def cycle_bounds(reset_day: int | None, today: date) -> tuple[date, date]:
    """The `[start, end)` vendor cycle `today` falls inside.

    Port of codeburn's `computePeriodFromResetDay`. If `today`'s day-of-month
    is on or after the reset day, the cycle started this month and ends next
    month on the same day; otherwise the cycle started last month and ends
    this month. `end` is exclusive, matching every other `[start, end)`
    window in this codebase (`ModelPrice.valid_to`, `attribution.periods`).

    Month-length edge case (why the clamp above matters): a plan with
    `reset_day=28` evaluated on Jan 31 has already rolled over -- 31 >= 28 --
    so the cycle is `[Jan 28, Feb 28)`, not `[Jan 28, Mar 1)`. There is no
    31st to preserve; the boundary is always the same day-of-month.
    """
    day = clamp_reset_day(reset_day)
    year, month0 = today.year, today.month - 1

    if today.day >= day:
        start = date(year, month0 + 1, day)
        end_year, end_month0 = _add_months(year, month0, 1)
        end = date(end_year, end_month0 + 1, day)
    else:
        start_year, start_month0 = _add_months(year, month0, -1)
        start = date(start_year, start_month0 + 1, day)
        end = date(year, month0 + 1, day)

    return start, end


def days_in_cycle(start: date, end: date) -> int:
    """Whole days spanned by `[start, end)` -- for the `day N of M` display."""
    return (end - start).days


def day_of_cycle(start: date, today: date) -> int:
    """1-indexed day-of-cycle for display ("day 18 of 31")."""
    return (today - start).days + 1


@dataclass(frozen=True)
class Pace:
    """Mirrors codeburn's `QuotaPace`.

    `expected_fraction`/`delta_fraction` are fractions of the plan's monthly
    price (spend / plan cost), not fractions of the time window -- codeburn's
    quota windows are natively 0..1 (usedFraction is already a quota
    fraction); a vendor plan's natural unit is money, so `used_fraction` here
    is `spent_micros / plan_cost_micros`, computed by `pace()` before the
    guards run. `exhausts_at` is `None` -- never a fabricated value -- exactly
    when the guards below say there is nothing defensible to project.
    """

    expected_fraction: float
    delta_fraction: float
    projected_at_cycle_end: float
    exhausts_at: datetime | None = None


def pace(
    spent_micros: int,
    plan_cost_micros: int,
    window_start: datetime,
    window_end: datetime,
    now: datetime,
) -> Pace | None:
    """Whole-cycle linear pace, with codeburn's `computePace` guards ported
    exactly. Returns `None` -- never a fabricated value -- when the guards
    say there is nothing defensible to say yet.

    `plan_cost_micros` stands in for codeburn's quota "limit": the natural
    0..1 axis for a vendor plan is spend against the price the tenant is
    already paying, the same way a quota window's axis is usage against its
    cap. Guards, in the same order codeburn checks them, each one a place a
    plausible-looking number would otherwise have been wrong:

    1. A non-positive window can't have an elapsed fraction -- avoids a
       divide-by-zero that would otherwise need its own special case.
    2. `now` outside `[window_start, window_end]` (before the cycle started,
       or the reading is stale past its end) means a pace here would neither
       confirm nor project anything real.
    3. Fewer than `PACE_MIN_ELAPSED_FRACTION` of the cycle elapsed: projecting
       a 30-day cycle off its first few hours is noise, not signal.
    4. A non-positive `plan_cost_micros` (no price configured, or priced at
       zero) would make `used_fraction` a division by zero / NaN, which would
       otherwise sail through the `min`/`max` clamp below and poison every
       field it touches -- unknown price means no pace, not a NaN pace.
    5. `used_fraction >= 1`: the plan is already over its price this cycle,
       so the bar already says it, and a "projection" would be reporting
       something that has already happened rather than forecasting it.
    """
    window_seconds = (window_end - window_start).total_seconds()
    if window_seconds <= 0:
        return None

    elapsed_seconds = (now - window_start).total_seconds()
    remaining_seconds = window_seconds - elapsed_seconds
    if remaining_seconds <= 0 or elapsed_seconds < 0:
        return None

    expected_fraction = elapsed_seconds / window_seconds
    if expected_fraction < PACE_MIN_ELAPSED_FRACTION:
        return None

    if plan_cost_micros <= 0:
        return None
    used_fraction = spent_micros / plan_cost_micros
    if math.isnan(used_fraction) or not math.isfinite(used_fraction):
        return None

    used = min(max(used_fraction, 0.0), 1.0)
    if used >= 1:
        return None

    projected_at_cycle_end = used / expected_fraction
    exhausts_at: datetime | None = None
    if projected_at_cycle_end > 1 and window_seconds > PACE_ETA_MAX_WINDOW_SECONDS:
        used_per_second = used / elapsed_seconds if elapsed_seconds > 0 else 0.0
        if used_per_second > 0:
            seconds_to_exhaustion = (1 - used) / used_per_second
            exhausts_at = now + timedelta(seconds=seconds_to_exhaustion)

    return Pace(
        expected_fraction=expected_fraction,
        delta_fraction=used - expected_fraction,
        projected_at_cycle_end=projected_at_cycle_end,
        exhausts_at=exhausts_at,
    )


def projected_cycle_end_micros(
    spent_micros: int, cycle_pace: Pace | None, plan_cost_micros: int
) -> int | None:
    """The projected total spend at cycle end, in micros -- `None` exactly
    when `cycle_pace` is `None`. `projected_at_cycle_end` is a fraction of
    `plan_cost_micros`; this converts it back to money for the API response,
    kept as a separate function so `pace()` itself stays unit-agnostic like
    codeburn's `computePace`."""
    if cycle_pace is None:
        return None
    return round(cycle_pace.projected_at_cycle_end * plan_cost_micros)
