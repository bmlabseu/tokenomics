"""Record which plan pays for a developer's agent usage.

Sourced from the vendor rather than guessed. Anthropic's Claude Code usage
report states `customer_type` ("api" or "subscription") and `subscription_type`
("team" or "enterprise") per actor per day, which is a far better answer than
anything we could infer from spend patterns -- a quiet month on a seat and a
quiet month on metered billing look identical from the outside.

Learning the plan is the moment old rows can finally be classified, so this
restates the unknowns it just resolved. See analytics.restate for why that
fills unknowns only and never overwrites a mode already recorded.
"""

from __future__ import annotations

import logging

from tenants.models import Developer, DeveloperIdentity

logger = logging.getLogger(__name__)

# Vendor vocabulary to ours. Anything unrecognised is left alone rather than
# defaulted: guessing "metered" would report money that may never be charged.
MODE_BY_CUSTOMER_TYPE = {
    "api": "metered",
    "subscription": "subscription",
}


def record_plan(tenant_id: int, email: str, customer_type: str, plan: str = "") -> bool:
    """Set a developer's billing mode from a vendor observation.

    Returns True when something changed, so the caller can decide whether the
    restatement is worth running.
    """
    mode = MODE_BY_CUSTOMER_TYPE.get((customer_type or "").lower())
    if not mode or not email:
        return False

    developer_id = (
        DeveloperIdentity.objects.filter(
            tenant_id=tenant_id,
            kind__in=[DeveloperIdentity.Kind.ANTHROPIC_EMAIL, DeveloperIdentity.Kind.GIT_EMAIL],
            value__iexact=email,
        )
        .values_list("developer_id", flat=True)
        .first()
    )
    if not developer_id:
        # No resolved person yet. The identity spine will link them later and
        # the next sync records the plan then; inventing a Developer here would
        # put a second row beside the one resolution is about to create.
        return False

    from identity.plan_history import record
    from tenants.models import DeveloperPlan

    developer = Developer.objects.filter(pk=developer_id).first()
    if developer is None:
        return False

    # A new period, never an edit: rewriting the open row would restate months
    # that were already reported.
    changed = record(
        developer,
        billing_mode=mode,
        plan=plan or "",
        source=DeveloperPlan.Source.VENDOR,
    )
    if changed:
        from otlp.enrich import invalidate_plan

        invalidate_plan(str(tenant_id), str(developer_id))
        logger.info(
            "Recorded billing plan",
            extra={"tenant_id": tenant_id, "developer_id": developer_id, "mode": mode},
        )
    return changed


def record_from_claude_code(tenant_id: int, rows: list[dict]) -> int:
    """Apply every plan observation in a Claude Code usage report page."""
    changed = 0
    for row in rows:
        actor = row.get("actor") or {}
        if actor.get("type") != "user_actor":
            # An api_actor is a key, not a person, and has no seat.
            continue
        changed += record_plan(
            tenant_id,
            (actor.get("email_address") or "").strip().lower(),
            row.get("customer_type") or "",
            row.get("subscription_type") or "",
        )
    return changed
