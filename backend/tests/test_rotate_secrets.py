"""Secret rotation: the round-trip claim, `--check`, idempotence, and the
one failure mode rotation cannot fix (a row no configured key can read)."""

from __future__ import annotations

import io

import pytest
from cryptography.fernet import Fernet
from django.core.management import call_command

from connectors import secrets
from notifications.models import NotificationTarget

pytestmark = pytest.mark.django_db

KEY_OLD = Fernet.generate_key().decode()
KEY_NEW = Fernet.generate_key().decode()
KEY_UNKNOWN = Fernet.generate_key().decode()


def _run(*args) -> str:
    out = io.StringIO()
    call_command("rotate_secrets", *args, stdout=out, stderr=out)
    return out.getvalue()


@pytest.fixture
def target(tenant_a, settings):
    settings.CRYPTOGRAPHY_KEYS = [KEY_OLD]
    row = NotificationTarget(
        tenant=tenant_a, kind=NotificationTarget.Kind.WEBHOOK, address="https://hooks.example/x"
    )
    row.set_secret("original-secret")
    row.save()
    return row


def test_needs_rotation_is_false_on_the_current_key(target, settings):
    assert secrets.needs_rotation(target.secret_encrypted) is False


def test_needs_rotation_is_true_once_the_key_is_no_longer_first(target, settings):
    settings.CRYPTOGRAPHY_KEYS = [KEY_NEW, KEY_OLD]
    assert secrets.needs_rotation(target.secret_encrypted) is True


def test_rotate_reencrypts_onto_the_current_key_and_preserves_the_plaintext(target, settings):
    settings.CRYPTOGRAPHY_KEYS = [KEY_NEW, KEY_OLD]
    rotated = secrets.rotate(target.secret_encrypted)

    assert secrets.decrypt(rotated) == "original-secret"
    assert secrets.needs_rotation(rotated) is False


def test_needs_rotation_raises_for_a_row_no_configured_key_can_read(settings):
    settings.CRYPTOGRAPHY_KEYS = [KEY_OLD]
    ciphertext = Fernet(KEY_UNKNOWN).encrypt(b"orphaned")
    settings.CRYPTOGRAPHY_KEYS = [KEY_NEW]  # KEY_OLD retired too, nothing matches

    with pytest.raises(secrets.SecretUnavailable):
        secrets.needs_rotation(ciphertext)


# -- the management command ---------------------------------------------------


def test_the_command_rotates_a_row_onto_the_new_key(target, settings):
    settings.CRYPTOGRAPHY_KEYS = [KEY_NEW, KEY_OLD]

    output = _run()
    assert "1 rotated" in output

    target.refresh_from_db()
    assert secrets.needs_rotation(target.secret_encrypted) is False
    assert secrets.decrypt(target.secret_encrypted) == "original-secret"


def test_the_command_is_idempotent(target, settings):
    settings.CRYPTOGRAPHY_KEYS = [KEY_NEW, KEY_OLD]
    _run()

    second_run = _run()
    assert "0 rotated" in second_run


def test_check_mode_reports_without_changing_anything(target, settings):
    settings.CRYPTOGRAPHY_KEYS = [KEY_NEW, KEY_OLD]
    before = bytes(NotificationTarget.objects.get(pk=target.pk).secret_encrypted)

    output = _run("--check")
    assert "needs rotation" in output
    assert "1 need rotation" in output

    after = bytes(NotificationTarget.objects.get(pk=target.pk).secret_encrypted)
    assert before == after


def test_the_command_reports_an_unreadable_row_without_crashing(target, settings):
    orphaned = NotificationTarget(
        tenant=target.tenant,
        kind=NotificationTarget.Kind.WEBHOOK,
        address="https://hooks.example/y",
    )
    orphaned.secret_encrypted = Fernet(KEY_UNKNOWN).encrypt(b"orphaned-secret")
    orphaned.save()

    settings.CRYPTOGRAPHY_KEYS = [KEY_NEW, KEY_OLD]
    output = _run()

    assert "unreadable by any configured key" in output
    assert "1 unreadable" in output
    # The readable row still gets rotated despite the other row's failure.
    target.refresh_from_db()
    assert secrets.needs_rotation(target.secret_encrypted) is False


def test_the_command_refuses_to_run_with_no_configured_keys(settings):
    settings.CRYPTOGRAPHY_KEYS = []
    with pytest.raises(Exception, match="CRYPTOGRAPHY_KEYS is empty"):
        call_command("rotate_secrets")
