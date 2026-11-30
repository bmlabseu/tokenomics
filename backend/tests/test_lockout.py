"""Per-email failed-login backoff math."""

from __future__ import annotations

from django.core.cache import cache

from accounts import lockout

EMAIL = "victim@acme.example"


def setup_function():
    cache.clear()


def test_the_first_four_failures_never_lock_the_account():
    for _ in range(lockout.FREE_ATTEMPTS - 1):
        lockout.record_failure(EMAIL)
        locked, _ = lockout.locked_out(EMAIL)
        assert locked is False


def test_the_fifth_failure_locks_for_one_minute():
    for _ in range(lockout.FREE_ATTEMPTS):
        lockout.record_failure(EMAIL)

    locked, retry_after = lockout.locked_out(EMAIL)
    assert locked is True
    assert 0 < retry_after <= lockout.BASE_LOCKOUT_SECONDS + 1


def test_each_further_failure_doubles_the_lockout_up_to_the_cap():
    for _ in range(lockout.FREE_ATTEMPTS + 1):  # 6th failure
        lockout.record_failure(EMAIL)
    _, retry_after = lockout.locked_out(EMAIL)
    assert lockout.BASE_LOCKOUT_SECONDS < retry_after <= 2 * lockout.BASE_LOCKOUT_SECONDS + 1

    for _ in range(20):  # enough doublings to blow past the cap
        lockout.record_failure(EMAIL)
    _, retry_after = lockout.locked_out(EMAIL)
    assert retry_after <= lockout.MAX_LOCKOUT_SECONDS + 1


def test_a_success_clears_the_counter():
    for _ in range(lockout.FREE_ATTEMPTS):
        lockout.record_failure(EMAIL)
    assert lockout.locked_out(EMAIL)[0] is True

    lockout.record_success(EMAIL)
    assert lockout.locked_out(EMAIL) == (False, 0)


def test_lockout_is_keyed_by_email_case_insensitively_and_trimmed():
    for _ in range(lockout.FREE_ATTEMPTS):
        lockout.record_failure("  Victim@Acme.Example  ")
    locked, _ = lockout.locked_out(EMAIL)
    assert locked is True


def test_an_untouched_email_is_never_locked():
    assert lockout.locked_out("nobody@acme.example") == (False, 0)
