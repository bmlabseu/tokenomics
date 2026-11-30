"""Provision a tenant by hand -- the design-partner path, before self-serve exists.

    manage.py provision_tenant --slug acme --name "Acme, Inc" --shape organisation \
        --owner-email cto@acme.example

Prints a generated password once, the same way an ingest key is issued once
and never shown again. There is no password-reset flow yet, so write it down.
"""

from __future__ import annotations

import secrets

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from accounts.models import Membership
from tenants import provisioning
from tenants.models import Tenant


class Command(BaseCommand):
    help = "Create a tenant and its owner, or attach a new tenant to an existing user."

    def add_arguments(self, parser) -> None:
        parser.add_argument("--slug", required=True, help="URL-safe, must not already exist.")
        parser.add_argument("--name", required=True)
        parser.add_argument("--shape", choices=[c[0] for c in Tenant.Shape.choices], required=True)
        parser.add_argument("--owner-email", required=True)
        parser.add_argument(
            "--attach",
            action="store_true",
            help=(
                "Allow --owner-email to match an existing user, adding this tenant "
                "as a second organisation for them. Without this flag a matching "
                "email is refused, so a typo cannot silently bootstrap a stranger "
                "as owner of a new organisation."
            ),
        )

    def handle(self, *args, **options) -> None:
        owner_email = options["owner_email"].strip().lower()
        existing = get_user_model().objects.filter(email__iexact=owner_email).exists()
        if existing and not options["attach"]:
            raise CommandError(
                f"{owner_email} already has an account. Pass --attach to add this "
                "tenant to it, if that is really what you mean."
            )

        try:
            slug = provisioning.slug_for(options["slug"])
        except provisioning.SlugTaken as exc:
            raise CommandError(f"Slug {exc} is already in use.") from exc
        except ValueError as exc:
            raise CommandError(str(exc)) from exc

        password = None if existing else secrets.token_urlsafe(18)
        result = provisioning.provision(
            slug=slug,
            name=options["name"],
            shape=options["shape"],
            owner_email=owner_email,
            owner_password=password,
            membership_source=Membership.Source.MANUAL,
        )

        self.stdout.write(f"Tenant {result.tenant.slug!r} created.")
        if result.user_created:
            self.stdout.write(f"Owner account created: {owner_email}")
            self.stdout.write(f"Password (shown once): {password}")
        else:
            self.stdout.write(f"Attached to existing account: {owner_email}")
