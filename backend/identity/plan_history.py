"""Reading and writing a developer's plan history.

The rule everywhere: a plan change opens a new row and closes the old one, it
never edits the old one. Editing would restate months that were already
reported, which is the same mistake as recomputing a closed period.
"""

from __future__ import annotations

from datetime import date, datetime

from django.db import transaction
from django.utils import timezone

from tenants.models import DeveloperPlan


def current(developer_id: str) -> DeveloperPlan | None:
    return DeveloperPlan.objects.filter(developer_id=developer_id, valid_to__isnull=True).first()


def plan_at(developer_id: str, moment: datetime) -> DeveloperPlan | None:
    """The plan in force at a moment, or None if we knew of none yet."""
    return (
        DeveloperPlan.objects.filter(developer_id=developer_id, valid_from__lte=moment)
        .filter(models_q(moment))
        .order_by("-valid_from")
        .first()
    )


def models_q(moment: datetime):
    from django.db.models import Q

    return Q(valid_to__isnull=True) | Q(valid_to__gt=moment)


@transaction.atomic
def record(
    developer,
    *,
    billing_mode: str,
    plan: str = "",
    source: str = DeveloperPlan.Source.VENDOR,
    effective_from: datetime | None = None,
) -> bool:
    """Open a new period if this differs from what is currently in force.

    Returns True when the history changed. Idempotent: re-reading the same plan
    from a daily sync must not open a row a day, or a month's seat cost would
    multiply by the number of times we looked.
    """
    moment = effective_from or timezone.now()
    open_row = current(str(developer.pk))

    if open_row and open_row.billing_mode == billing_mode and open_row.plan == (plan or ""):
        return False

    if open_row:
        # A correction arriving before the row it corrects would invert the
        # window; treat it as effective now rather than writing a negative one.
        open_row.valid_to = max(moment, open_row.valid_from)
        open_row.save(update_fields=["valid_to"])

    DeveloperPlan.objects.create(
        tenant=developer.tenant,
        developer=developer,
        billing_mode=billing_mode,
        plan=plan or "",
        source=source,
        valid_from=moment,
    )

    # Kept in step so the ingestion path can stamp without a join per event.
    developer.billing_mode = billing_mode
    developer.billing_plan = plan or ""
    developer.billing_observed_at = moment
    developer.save(update_fields=["billing_mode", "billing_plan", "billing_observed_at"])
    return True


def months_in_force(developer_id: str, start: date, end: date) -> dict[str, int]:
    """How many whole months each plan was in force, across the window.

    Whole months because a seat bills whole months. A switch mid-month means
    both plans were paid for that month -- the old one was already charged and
    the new one starts charging -- so both are counted rather than split, which
    is what the customer's statements will show.
    """
    rows = list(
        DeveloperPlan.objects.filter(developer_id=developer_id)
        .filter(valid_from__date__lte=end)
        .filter(models_q(timezone.make_aware(datetime.combine(start, datetime.min.time()))))
        .order_by("valid_from")
    )
    if not rows:
        return {}

    counts: dict[str, int] = {}
    for row in rows:
        if row.billing_mode != "subscription" or not row.plan:
            continue
        first = max(start, row.valid_from.date())
        last = end if row.valid_to is None else min(end, row.valid_to.date())
        if first > last:
            continue
        months = (last.year - first.year) * 12 + (last.month - first.month) + 1
        counts[row.plan] = counts.get(row.plan, 0) + months
    return counts


@transaction.atomic
def correct(developer, *, billing_mode: str, plan: str = "") -> None:
    """Amend the current period in place, instead of opening a new one.

    A switch and a correction look identical in the data and mean opposite
    things. Someone moving from Pro to Max on the 20th genuinely paid for both
    that month, so `record` opens a period and both are billed. Someone
    discovering that a seat labelled `max` was always `max_5x` has changed
    nothing about what was paid -- opening a period there would invent a second
    seat charge out of a relabelling.

    So this rewrites, and the caller decides which happened. There is no way to
    infer it: the vendor reports neither, and only a person knows whether the
    plan changed or the record of it was wrong.
    """
    open_row = current(str(developer.pk))
    if open_row is None:
        record(developer, billing_mode=billing_mode, plan=plan, source=DeveloperPlan.Source.ADMIN)
        return

    open_row.billing_mode = billing_mode
    open_row.plan = plan or ""
    open_row.source = DeveloperPlan.Source.ADMIN
    open_row.save(update_fields=["billing_mode", "plan", "source"])

    developer.billing_mode = billing_mode
    developer.billing_plan = plan or ""
    developer.save(update_fields=["billing_mode", "billing_plan"])
