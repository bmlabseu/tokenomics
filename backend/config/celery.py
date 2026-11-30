"""Celery application and the beat schedule.

Every entry here must name a registered task — `test_celery_wiring.py` asserts
it. A schedule that names a task nobody wrote fails silently at runtime, which
is how per-PR attribution shipped without ever running.
"""

from __future__ import annotations

import logging
import os

from celery import Celery
from celery.schedules import crontab
from celery.signals import task_failure

from common.metrics import CELERY_TASK_FAILURES_TOTAL

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.dev")

app = Celery("tokenomics")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()

logger = logging.getLogger(__name__)


@task_failure.connect
def _on_task_failure(sender=None, task_id=None, exception=None, **kwargs) -> None:
    """A failing beat task used to be a warning in the worker log and nothing
    else -- `CELERY_RESULT_BACKEND = None` means nobody polls for the result,
    so nobody ever noticed. This is the one place that makes a broken
    reconcile/rollup/mirror task visible: a metric an alert can fire on, and
    an ERROR line with the task identity for whoever answers that alert.
    """
    task_name = sender.name if sender is not None else "unknown"
    CELERY_TASK_FAILURES_TOTAL.labels(task=task_name).inc()
    logger.error(
        "Celery task failed",
        extra={"task": task_name, "task_id": task_id},
        exc_info=exception,
    )


app.conf.beat_schedule = {
    # --- Tier 0: vendor usage APIs -------------------------------------
    # Re-pulls trailing days because Anthropic finalises a day some hours after
    # it closes; a single midnight pull undercounts.
    "anthropic-sync": {
        "task": "connectors.tasks.sync_all_tenants",
        "schedule": crontab(minute="7"),
    },
    # --- Production agent spend ----------------------------------------
    "litellm-poll": {
        "task": "connectors.litellm.poll_all_tenants",
        "schedule": crontab(minute="*/15"),
    },
    # Copies newly-polled AgentSpendRow rows into fact_api_request. Offset by
    # five minutes from litellm-poll so a run always has something fresh to
    # find rather than racing the poll that produced it.
    "mirror-agent-spend": {
        "task": "connectors.agent_spend.mirror_agent_spend",
        "schedule": crontab(minute="5-59/15"),
    },
    # --- Generic (non-Anthropic) vendor pulls --------------------------
    # One fan-out task over every enabled ConnectorConnection, so each vendor
    # syncs as its own task and a slow one never holds the others open.
    "generic-sync": {
        "task": "connectors.tasks.sync_all_connectors",
        "schedule": crontab(minute="*/30"),
    },
    # --- VCS ------------------------------------------------------------
    # GitHub does not retry failed webhook deliveries, so this sweep is the
    # actual safety net rather than delivery replay.
    "sweep-installations": {
        "task": "vcs.tasks.sweep_all_installations",
        "schedule": crontab(hour="3", minute="0"),
    },
    # Walks installations rather than repositories, so it reaches a repository
    # added to an installation since the last discovery run -- the gap
    # `sweep-installations` above cannot close on its own. Offset by ten
    # minutes so the two nightly sweeps do not both hit every provider's API
    # in the same instant.
    "sweep-vcs-discovery": {
        "task": "vcs.tasks.sweep_installations",
        "schedule": crontab(hour="3", minute="10"),
    },
    # The task that makes per-PR attribution exist. Sessions arrive late from
    # laptops that were asleep, so a PR is not final when its merge lands.
    "relink-recent-prs": {
        "task": "vcs.tasks.relink_recent_pull_requests",
        "schedule": crontab(minute="*/10"),
    },
    "mirror-pr-links": {
        "task": "vcs.tasks.mirror_pr_links",
        "schedule": 300.0,
    },
    # --- Sessions --------------------------------------------------------
    "mirror-session-intervals": {
        "task": "ingest.tasks.mirror_session_intervals",
        "schedule": 60.0,
    },
    # An interval left open by a crashed session otherwise bills unbounded time
    # through the branch rung's `valid_to is None` path.
    "close-stale-sessions": {
        "task": "ingest.tasks.close_stale_sessions",
        "schedule": crontab(minute="*/15"),
    },
    # --- Identity ---------------------------------------------------------
    "resolve-identities": {
        "task": "identity.tasks.resolve_all_tenants",
        "schedule": crontab(minute="*/30"),
    },
    "mirror-accounts": {
        "task": "identity.tasks.mirror_accounts",
        "schedule": crontab(minute="*/20"),
    },
    "mirror-enrollments": {
        "task": "identity.tasks.mirror_enrollments",
        "schedule": crontab(minute="*/20"),
    },
    "link-login-users": {
        "task": "identity.tasks.link_login_users",
        "schedule": crontab(minute="*/30"),
    },
    # --- Attribution ------------------------------------------------------
    "mirror-attribution-runs": {
        "task": "attribution.tasks.mirror_attribution_runs",
        "schedule": 300.0,
    },
    # --- Pricing -----------------------------------------------------------
    # Daily and early, so a vendor's price change is reflected before anyone
    # reads yesterday's numbers. Reconciliation only writes when two independent
    # sources agree, so a bad day at one of them changes nothing.
    "reconcile-prices": {
        "task": "pricing.tasks.reconcile_prices",
        "schedule": crontab(hour="4", minute="30"),
    },
    "rollup-pr-daily": {
        "task": "analytics.tasks.rollup_pr_daily",
        "schedule": crontab(minute="20"),
    },
    # Nightly sum-of-parts check. Runs after the rollup job has had its steady
    # cadence of rebuilds; drift here means a materialised view chain stopped
    # feeding the tables every dashboard reads, which has no other symptom.
    "reconcile-smoke": {
        "task": "analytics.tasks.reconcile_smoke",
        "schedule": crontab(hour="3", minute="30"),
    },
    # Finance wants a number that stops moving. The 5th gives sleeping laptops
    # a working week to upload; close.py refuses while any interval in the
    # month is still open, so a refused tenant is retried the next day.
    "close-previous-period": {
        "task": "attribution.tasks.close_previous_period",
        "schedule": crontab(day_of_month="5-12", hour="4", minute="15"),
    },
    # Daily, and deliberately not more often. Every run issues ClickHouse
    # mutations that rewrite parts, and retention is a boundary measured in
    # days -- running hourly would multiply the rewrite cost by 24 to move a
    # deletion forward by less than the granularity of the promise.
    "enforce-retention": {
        "task": "tenants.tasks.enforce_retention",
        "schedule": crontab(hour="3", minute="40"),
    },
    # --- Notifications -----------------------------------------------------
    # Monday morning, UTC. `Tenant` carries no timezone field to be "local" to,
    # so this is the same choice `close-previous-period` already makes for a
    # monthly deadline: one clock for every tenant rather than a per-tenant
    # offset nothing else in the schema tracks.
    "send-weekly-digests": {
        "task": "notifications.tasks.send_weekly_digests",
        "schedule": crontab(day_of_week="monday", hour="7", minute="0"),
    },
    # Hourly, matching the cadence of the other admission/quota tasks --
    # frequent enough that a budget alert arrives within the hour it was
    # crossed, infrequent enough that it is one more ClickHouse read per
    # tenant per hour, not per minute.
    "evaluate-budgets": {
        "task": "notifications.tasks.evaluate_budgets",
        "schedule": crontab(minute="15"),
    },
    # --- Recommendations -----------------------------------------------
    # Nightly, and early: a re-detection needs to have run before an admin's
    # morning coffee, and before measure-recommendations below re-measures
    # anything this same run just refreshed the evidence for.
    "evaluate-recommendations": {
        "task": "recommendations.tasks.evaluate_recommendations",
        "schedule": crontab(hour="6", minute="0"),
    },
    # Thirty minutes after detection, so a recommendation created moments ago
    # by the run above is never mistaken for one already three days old.
    "measure-recommendations": {
        "task": "recommendations.tasks.measure_recommendations",
        "schedule": crontab(hour="6", minute="30"),
    },
    # Monday morning, matching send-weekly-digests below -- one clock for
    # every weekly send in the product, not a per-feature offset.
    "deliver-new-recommendations": {
        "task": "recommendations.tasks.deliver_new_recommendations",
        "schedule": crontab(day_of_week="monday", hour="7", minute="30"),
    },
    # --- Billing -------------------------------------------------------
    # Daily, matching the cadence `docs/commercial-model.md` recommends: the
    # meter is a running total for the month in progress, recomputed from
    # scratch each day rather than accumulated incrementally, so a
    # restatement in the attribution layer is reflected the next run.
    "roll-billing-meters": {
        "task": "billing.tasks.roll_meters",
        "schedule": crontab(hour="5", minute="0"),
    },
    # Early in the month, after roll-billing-meters has had a final run
    # against the closed month's data.
    "close-previous-billing-period": {
        "task": "billing.tasks.close_previous_billing_period",
        "schedule": crontab(day_of_month="2", hour="5", minute="30"),
    },
}

# Deliberately not scheduled, because the underlying feature does not exist yet.
# A no-op task registered only to satisfy the schedule would be worse than an
# absent one: it reports success and nobody notices the gap.
#
#   vcs.tasks.replay_failed_deliveries   GitHub delivery-replay API not built
#
# `vcs.tasks.reconcile_gitlab_webhooks` was listed here until the GitLab
# provider landed, and is not a task any more. `sweep_all_installations` walks
# every repository and `collect_pull_requests` dispatches on the installation's
# own provider, so GitLab reconciles through the same nightly sweep as GitHub
# rather than through a second one that would drift from it.
UNIMPLEMENTED_SCHEDULES = ("vcs.tasks.replay_failed_deliveries",)
