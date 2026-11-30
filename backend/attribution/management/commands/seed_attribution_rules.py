"""Seed the default rule set for any tenant that has none."""

from __future__ import annotations

from django.core.management.base import BaseCommand

from attribution.defaults import seed_all_tenants


class Command(BaseCommand):
    help = "Ensure every tenant has an attribution rule set."

    def handle(self, *args, **options) -> None:
        self.stdout.write(f"{seed_all_tenants()} tenants have a rule set")
