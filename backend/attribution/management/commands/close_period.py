"""Close one tenant's month from the command line, or preview what closing it
would do.

The operator surface for `attribution.close`: the beat task
(`close_previous_period`) never passes `force`, so an operator closing a
tenant that has gone dark for good (an offboarded customer, a dead pilot) has
to come here.
"""

from __future__ import annotations

from datetime import datetime

from django.core.management.base import BaseCommand, CommandError

from attribution import close
from attribution.models import PeriodClosed
from tenants.models import Tenant


class Command(BaseCommand):
    help = "Close a tenant's month, or preview what closing it would do."

    def add_arguments(self, parser) -> None:
        parser.add_argument("--tenant", required=True, help="Tenant slug.")
        parser.add_argument("--period", required=True, help="Period to close, YYYY-MM.")
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report the guard's findings and the ledger preview; write nothing.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Close despite open intervals or late sessions.",
        )
        parser.add_argument(
            "--grace-days",
            type=int,
            default=None,
            help="Override ATTRIBUTION_CLOSE_GRACE_DAYS for this run.",
        )

    def handle(self, *args, **options) -> None:
        try:
            tenant = Tenant.objects.get(slug=options["tenant"])
        except Tenant.DoesNotExist as exc:
            raise CommandError(f"No tenant with slug {options['tenant']!r}") from exc

        try:
            period = datetime.strptime(options["period"], "%Y-%m").date()
        except ValueError as exc:
            raise CommandError("--period must be YYYY-MM") from exc

        grace_kwargs = (
            {} if options["grace_days"] is None else {"grace_days": options["grace_days"]}
        )

        if options["dry_run"]:
            self._report(close.check(tenant, period, **grace_kwargs))
            return

        try:
            closed = close.close(tenant, period, force=options["force"], **grace_kwargs)
        except close.CloseRefused as exc:
            self._report(exc.check)
            raise CommandError(
                f"{period:%Y-%m} refused; rerun with --force once ready, or once the "
                "sessions above have synced"
            ) from exc
        except PeriodClosed as exc:
            raise CommandError(str(exc)) from exc

        self.stdout.write(
            self.style.SUCCESS(
                f"Closed {tenant.slug} {period:%Y-%m}: {closed.row_count} rows, "
                f"${closed.cost_usd_derived_micros / 1_000_000:.6f}, "
                f"ruleset v{closed.ruleset_version}"
            )
        )

    def _report(self, result: close.CloseCheck) -> None:
        self.stdout.write(f"period:            {result.period:%Y-%m}")
        self.stdout.write(f"already_closed:    {result.already_closed}")
        self.stdout.write(f"open_intervals:    {result.open_intervals}")
        self.stdout.write(f"late_sessions:     {result.late_sessions}")
        self.stdout.write(f"ledger_preview:    ${result.ledger_preview_micros / 1_000_000:.6f}")
