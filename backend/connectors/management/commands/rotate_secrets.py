"""Re-encrypt every stored credential onto the current signing key.

    manage.py rotate_secrets            # rotate everything readable
    manage.py rotate_secrets --check    # list what still needs it; changes nothing

Run this after prepending a new key to `CRYPTOGRAPHY_KEYS` and deploying it,
before removing any retired key from the list -- `--check` is what tells you
it is safe to remove one. Idempotent and resumable: it walks each credential
table in primary-key batches, logging progress after every batch, and a row
already on the current key is a no-op (`connectors.secrets.rotate` verifies
before re-issuing) -- so a run interrupted partway through can simply be
started again from scratch with no risk of double-encrypting anything or
missing a row.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError

from connectors import secrets

BATCH_SIZE = 500


def _targets():
    """(model, field) for every stored `BinaryField` credential in the
    codebase. A table added later with its own encrypted column is one more
    entry here -- there is no other registry of "which fields are secrets"
    to fall out of sync with.
    """
    from connectors.generic import ConnectorConnection
    from connectors.litellm import LiteLLMConnection
    from notifications.models import NotificationTarget
    from tenants.models import AnthropicConnection
    from vcs.models import Installation

    return [
        (ConnectorConnection, "creds_encrypted"),
        (LiteLLMConnection, "master_key_encrypted"),
        (AnthropicConnection, "admin_key_encrypted"),
        (AnthropicConnection, "analytics_key_encrypted"),
        (Installation, "credentials_encrypted"),
        (Installation, "webhook_secret_encrypted"),
        (NotificationTarget, "secret_encrypted"),
    ]


class Command(BaseCommand):
    help = "Re-encrypt every stored credential onto CRYPTOGRAPHY_KEYS[0]."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--check",
            action="store_true",
            help="List rows still readable only by a retired key. Changes nothing.",
        )
        parser.add_argument("--batch-size", type=int, default=BATCH_SIZE)

    def handle(self, *args, **options) -> None:
        from django.conf import settings

        if not settings.CRYPTOGRAPHY_KEYS:
            raise CommandError("CRYPTOGRAPHY_KEYS is empty; nothing to rotate onto.")

        check_only = options["check"]
        batch_size = options["batch_size"]
        checked = rotated = stale = unreadable = 0

        for model, field in _targets():
            label = f"{model._meta.app_label}.{model.__name__}.{field}"
            last_pk = 0
            touched = 0
            while True:
                batch = list(
                    model.objects.exclude(**{f"{field}__isnull": True})
                    .filter(pk__gt=last_pk)
                    .order_by("pk")[:batch_size]
                )
                if not batch:
                    break

                for row in batch:
                    value = getattr(row, field)
                    if not value:
                        continue
                    checked += 1
                    try:
                        needs_it = secrets.needs_rotation(value)
                    except secrets.SecretUnavailable:
                        unreadable += 1
                        self.stderr.write(f"{label}#{row.pk}: unreadable by any configured key")
                        continue

                    if not needs_it:
                        continue
                    stale += 1
                    if check_only:
                        self.stdout.write(f"{label}#{row.pk}: needs rotation")
                        continue

                    setattr(row, field, secrets.rotate(value))
                    row.save(update_fields=[field])
                    rotated += 1

                last_pk = batch[-1].pk
                touched += len(batch)
                self.stdout.write(f"{label}: processed {touched} row(s), through pk={last_pk}")

        if check_only:
            self.stdout.write(
                self.style.SUCCESS(
                    f"{checked} checked, {stale} need rotation, {unreadable} unreadable."
                )
            )
        else:
            self.stdout.write(
                self.style.SUCCESS(
                    f"{checked} checked, {rotated} rotated, {unreadable} unreadable."
                )
            )
