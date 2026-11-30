"""backend/quota/pace.py -- the guards ported from CodeBurn's `computePace`
(src/quota.ts) and its Swift twin. Pure functions, no Django, no database."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from quota.pace import (
    QUOTA_PACE_ETA_MAX_WINDOW_SECONDS,
    QUOTA_PACE_MIN_ELAPSED_FRACTION,
    compute_pace,
)

NOW = datetime(2026, 9, 2, 12, 0, tzinfo=UTC)


def test_no_pace_below_the_minimum_elapsed_fraction():
    # A five_hour window that just started (1 minute in) is nowhere near the
    # 3% floor -- projecting a whole window off one minute is noise.
    resets_at = NOW + timedelta(hours=5) - timedelta(minutes=1)
    pace = compute_pace(
        used=1.0, limit_value=100.0, window_kind="five_hour", resets_at=resets_at, now=NOW
    )
    assert pace is None


def test_pace_appears_once_the_elapsed_floor_is_crossed():
    window_seconds = 5 * 3600
    elapsed = window_seconds * (QUOTA_PACE_MIN_ELAPSED_FRACTION + 0.01)
    resets_at = NOW + timedelta(seconds=window_seconds - elapsed)
    pace = compute_pace(
        used=10.0, limit_value=100.0, window_kind="five_hour", resets_at=resets_at, now=NOW
    )
    assert pace is not None
    assert 0 < pace.expected_fraction < 1


def test_ahead_of_pace_is_a_positive_delta():
    # Half the window elapsed, but already 80% used -- well ahead of a flat rate.
    resets_at = NOW + timedelta(hours=2.5)
    pace = compute_pace(
        used=80.0, limit_value=100.0, window_kind="five_hour", resets_at=resets_at, now=NOW
    )
    assert pace is not None
    assert pace.delta_fraction > 0
    assert pace.projected_at_reset > 1


def test_no_eta_on_windows_at_or_under_the_suppression_boundary():
    # five_hour is exactly at QUOTA_PACE_ETA_MAX_WINDOW_SECONDS (6h is the
    # cutoff; five_hour's nominal length is under it), so even a projection
    # that overflows past 100% never gets an exhaustion timestamp.
    resets_at = NOW + timedelta(hours=2)
    pace = compute_pace(
        used=90.0, limit_value=100.0, window_kind="five_hour", resets_at=resets_at, now=NOW
    )
    assert pace is not None
    assert pace.projected_at_reset > 1
    assert pace.exhausts_at is None


def test_eta_appears_on_a_longer_window_when_pace_overflows():
    # weekly's nominal length (7 days) is well over the 6h ETA-suppression
    # boundary, so an overflowing projection does get an exhaustion ETA.
    window_seconds = 7 * 24 * 3600
    assert window_seconds > QUOTA_PACE_ETA_MAX_WINDOW_SECONDS
    resets_at = NOW + timedelta(days=5)  # 2 of 7 days elapsed
    pace = compute_pace(
        used=50.0, limit_value=100.0, window_kind="weekly", resets_at=resets_at, now=NOW
    )
    assert pace is not None
    assert pace.projected_at_reset > 1
    assert pace.exhausts_at is not None
    assert pace.exhausts_at > NOW


def test_no_pace_once_the_window_is_exhausted():
    resets_at = NOW + timedelta(hours=2)
    pace = compute_pace(
        used=100.0, limit_value=100.0, window_kind="five_hour", resets_at=resets_at, now=NOW
    )
    assert pace is None


def test_no_pace_when_reset_is_in_the_past():
    resets_at = NOW - timedelta(minutes=1)
    pace = compute_pace(
        used=10.0, limit_value=100.0, window_kind="five_hour", resets_at=resets_at, now=NOW
    )
    assert pace is None


def test_no_pace_when_reset_is_further_out_than_one_window():
    # Clock/data skew guard: a five_hour window whose reset is 3 days away is
    # not a five_hour window at all.
    resets_at = NOW + timedelta(days=3)
    pace = compute_pace(
        used=10.0, limit_value=100.0, window_kind="five_hour", resets_at=resets_at, now=NOW
    )
    assert pace is None


def test_no_pace_without_a_limit():
    resets_at = NOW + timedelta(hours=2)
    pace = compute_pace(
        used=10.0, limit_value=None, window_kind="five_hour", resets_at=resets_at, now=NOW
    )
    assert pace is None

    pace_zero = compute_pace(
        used=10.0, limit_value=0.0, window_kind="five_hour", resets_at=resets_at, now=NOW
    )
    assert pace_zero is None


def test_credits_never_gets_a_pace():
    # `credits` has no nominal window length (WINDOW_SECONDS has no entry for
    # it) -- a balance is not a recurring window, so pace math never applies.
    resets_at = NOW + timedelta(days=30)
    pace = compute_pace(
        used=100.0, limit_value=500.0, window_kind="credits", resets_at=resets_at, now=NOW
    )
    assert pace is None


def test_no_pace_without_a_reset_time():
    pace = compute_pace(
        used=10.0, limit_value=100.0, window_kind="five_hour", resets_at=None, now=NOW
    )
    assert pace is None
