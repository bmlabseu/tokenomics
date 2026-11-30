"""One-off: stamp historical metric-derived facts with their origin.

Migration 0018 taught the metric path to mark itself (`context_source='metric'`),
which is what lets the rollups count a request once instead of once per token
type. That only applies to rows inserted after the migration -- everything
recorded before it has `context_source=''` regardless of which path produced it,
so a deployment that ran before 0018 still reports inflated request counts
after upgrading, silently, until this is run once.

Safe to run more than once: the WHERE clause only ever matches rows that are
still unstamped, so a second run matches nothing.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand

from analytics.restate import restate_metric_origin
from analytics.tasks import rollup_pr_daily


class Command(BaseCommand):
    help = "Stamp pre-migration fact rows with their true origin, then rebuild the rollups."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--skip-rollup",
            action="store_true",
            help="Restate the facts but leave the rollups to the next scheduled rebuild.",
        )

    def handle(self, *args, **options) -> None:
        matched = restate_metric_origin()
        if not matched:
            self.stdout.write("Nothing to restate; every fact row already carries an origin.")
            return

        self.stdout.write(f"Stamped {matched} fact rows as metric-derived.")

        if options["skip_rollup"]:
            self.stdout.write("Skipping the rollup rebuild, as asked; run it separately.")
            return

        # Wide enough to cover the whole of fact_api_request's own retention
        # (TTL toDateTime(ts) + INTERVAL 400 DAY, clickhouse/migrations/0001), so
        # every restated row falls inside the window rebuild() re-derives.
        # rebuild() is a delete-then-insert, so covering days that did not
        # change costs a query, not a wrong number.
        processed = rollup_pr_daily(days=400)
        self.stdout.write(f"Rebuilt rollups for {processed} tenant(s).")
