"""Envelope encryption for stored vendor credentials.

MultiFernet: the first key in CRYPTOGRAPHY_KEYS encrypts, every key decrypts,
so rotation is a deploy with the new key prepended.
"""

from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured


class SecretUnavailable(Exception):
    """No key could decrypt the stored value."""


def encrypt(plaintext: str) -> bytes:
    return _fernet().encrypt(plaintext.encode())


def decrypt(blob: bytes | memoryview | None) -> str:
    if not blob:
        raise SecretUnavailable("no stored credential")
    # psycopg hands back BinaryField columns as memoryview.
    raw = bytes(blob)
    try:
        return _fernet().decrypt(raw).decode()
    except InvalidToken as exc:
        raise SecretUnavailable("no configured key decrypts this credential") from exc


def rotate(blob: bytes | memoryview) -> bytes:
    """Re-encrypt onto the current (first) key.

    `MultiFernet.rotate` verifies the token against every configured key
    before re-issuing it under the first one -- the same policy `decrypt`
    enforces -- so a row already on the current key round-trips unchanged
    and `manage.py rotate_secrets` can call this unconditionally.
    """
    return _fernet().rotate(bytes(blob))


def needs_rotation(blob: bytes | memoryview) -> bool:
    """Whether `blob` decrypts only under a retired key -- i.e. one present
    in `CRYPTOGRAPHY_KEYS` but not first in it.

    Fernet's token format carries no key identifier, so "which key decrypted
    this" is answered by trying the *current* key alone first: if that
    succeeds, the row needs no rotation. Raises `SecretUnavailable` if no
    configured key can decrypt it at all -- a row rotation cannot fix and
    `manage.py rotate_secrets --check` must not silently call fine.
    """
    raw = bytes(blob)
    keys = settings.CRYPTOGRAPHY_KEYS
    if not keys:
        raise ImproperlyConfigured("CRYPTOGRAPHY_KEYS is empty; cannot handle credentials")

    try:
        Fernet(keys[0]).decrypt(raw)
    except InvalidToken:
        pass
    else:
        return False

    try:
        _fernet().decrypt(raw)
    except InvalidToken as exc:
        raise SecretUnavailable("no configured key decrypts this credential") from exc
    return True


def _fernet() -> MultiFernet:
    keys = settings.CRYPTOGRAPHY_KEYS
    if not keys:
        raise ImproperlyConfigured("CRYPTOGRAPHY_KEYS is empty; cannot handle credentials")
    return MultiFernet([Fernet(key) for key in keys])
