"""Reconciliation smoke: does sum-of-parts still equal the whole?

Invariant 11 is "shared and unattributed cost are rows, not nulls", and the
testable form of it is `sum(parts) == invoice`. The rollups are produced by
delete-then-insert jobs whose upstream materialised views can silently stop
firing (this exact class has shipped twice in this repository's history). A
dashboard that only reads rollups then keeps moving while nothing feeds it, and
no error appears anywhere.

This command compares what the fact table would sum to against what the
rollups say for each tenant's last full day, and exits non-zero on drift. Run
it nightly from beat; it is the alarm for the failure that otherwise has none.
"""

from __future__ import annotations

from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from analytics import guard


class Command(BaseCommand):
    help = "Fail when a day's rollups disagree with the facts beneath them."

    def add_arguments(self, parser) -> None:
        parser.add_argument("--day", help="Day to check (YYYY-MM-DD). Defaults to yesterday.")

    def handle(self, *args, **options) -> None:
        day = (
            timezone.localdate() - timedelta(days=1)
            if options["day"] is None
            else timezone.datetime.fromisoformat(options["day"]).date()
        )

        drift = self._check_day(day)
        if drift:
            for row in drift:
                self.stderr.write(self.style.WARNING(" ".join(row)))
            raise CommandError(f"{len(drift)} tenant rollup(s) drifted from their facts on {day}")

        self.stdout.write(self.style.SUCCESS(f"Reconciliation clean for {day}."))

    def _check_day(self, day) -> list[tuple[str, str, str, str]]:
        """(tenant, table, fact_sum, rollup_sum) for every tenant that drifted."""
        from tenants.models import Tenant

        drift = []
        for tenant_id in Tenant.objects.values_list("pk", flat=True):
            drift.extend(self._tenant_drift(str(tenant_id), day))
        return drift

    def _tenant_drift(self, tenant_id: str, day) -> list[tuple[str, str, str, str]]:
        # Whole facts vs. the developer rollup: the rollup is the smallest
        # surface every dashboard reads, and the fact table is the source it is
        # deleted-and-rebuilt from. If they disagree, a number someone budgets
        # from is wrong without any other symptom.
        checks = [
            (
                "agg_developer_daily",
                "SELECT sumMerge(cost_usd_derived_micros) FROM agg_developer_daily "
                "WHERE tenant_id = {tenant_id:String} AND day = {day:Date}",
                # `FINAL`: fact_api_request is a ReplacingMergeTree keyed on
                # request_uid (migration 0025) specifically so a replayed
                # batch does not read as drift here -- comparing a deduped
                # rollup against an un-deduped fact sum would fail this check
                # on every replay, which is the false alarm this command
                # exists not to raise. `subject_type = 'person'`: the
                # developer rollup excludes agent rows at the source
                # (migration 0024/analytics.tasks._DEVELOPER_DAILY), so the
                # fact side of the comparison must exclude them too, or every
                # tenant with agent spend drifts here by exactly that amount.
                "SELECT sum(cost_usd_derived_micros) "
                "FROM v_fact_billable(tenant_id = {tenant_id:String}) "
                "WHERE tenant_id = {tenant_id:String} AND toDate(ts) = {day:Date} "
                "AND subject_type = 'person'",
            )
        ]

        drift = []
        for table, rollup_sql, fact_sql in checks:
            rollup = self._sum(tenant_id, rollup_sql, day)
            fact = self._sum(tenant_id, fact_sql, day)
            if fact != rollup:
                drift.append((tenant_id, table, str(fact or 0), str(rollup or 0)))
        return drift

    def _sum(self, tenant_id: str, sql: str, day) -> int:
        rows = guard.TenantQuery(tenant_id).run(sql, {"day": day})
        if not rows:
            return 0
        value = next(iter(rows[0].values()), 0)
        return int(value or 0)
