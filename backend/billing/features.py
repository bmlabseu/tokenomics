"""Answers the `organizations:*` flags a tenant's plan grants.

Registered with `features.add_handler` from `BillingConfig.ready()`. Follows
the handler-chain contract: `None` defers to the next handler (or the core
default), never forces a flag off just because this tenant has no
subscription -- a self-hosted deployment with no billing app "installed" in
spirit must not have this handler's absence read as a denial.
"""

from __future__ import annotations


class BillingFeatureHandler:
    def has(self, name: str, tenant) -> bool | None:
        if tenant is None:
            return None

        # A reverse OneToOneField raises DoesNotExist on access rather than
        # returning None -- unlike a plain FK, there is no attribute to
        # `getattr(..., None)` around; the exception itself is the "no
        # subscription" signal a self-hosted tenant always produces here.
        from billing.models import BillingSubscription

        try:
            subscription = tenant.billing_subscription
        except BillingSubscription.DoesNotExist:
            return None

        if name in subscription.plan.grants_features:
            return True
        return None
