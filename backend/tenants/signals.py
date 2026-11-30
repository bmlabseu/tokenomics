"""Every tenant has a data policy, from the moment it exists.

`analytics.views` reads `tenant.policy` on every request, so a tenant without
one raises RelatedObjectDoesNotExist and returns 500 from every analytics
endpoint. Until now the only things that created the row were two management
commands, which meant a tenant made through the Django admin -- or by any
signup flow -- was born broken, and the failure surfaced as a server error on
the dashboard rather than anywhere near the cause.

A signal rather than an override of Tenant.save(): the policy is a separate
record with its own lifecycle, and `get_or_create` keeps this idempotent for
the commands that already create it themselves.
"""

from __future__ import annotations

from django.db.models.signals import post_save
from django.dispatch import receiver

from tenants.models import DataPolicy, Tenant


@receiver(post_save, sender=Tenant, dispatch_uid="tenants.ensure_data_policy")
def ensure_data_policy(sender, instance: Tenant, created: bool, **kwargs) -> None:
    if not created:
        return

    # Field defaults for anything not created through signup: TEAM_ONLY with a
    # group floor of five, the posture an EU works council would agree to. A
    # tenant that wants individual reporting says so.
    defaults = {}
    if instance.shape == Tenant.Shape.SOLO:
        # A one-person tenant IS a group of one. Left at the organisation
        # defaults, every query below the floor of five suppresses -- the
        # founder's own dashboard would show nothing, on their own data, with
        # no error explaining why. This is what local_setup.py and seed_demo.py
        # were both already setting by hand for exactly this reason.
        defaults = {
            "reporting_granularity": DataPolicy.Granularity.INDIVIDUAL,
            "min_group_size": 1,
            # The repository filter answers "is this the organisation's work or
            # this person's own?", and for a tenant of one there is no such
            # distinction to draw -- their local checkouts are the product.
            # Left at the organisation defaults, a solo user's dashboard would
            # be empty for exactly the repositories they care about most.
            "collect_local_repos": True,
            "collect_unknown_repos": True,
        }

    DataPolicy.objects.get_or_create(tenant=instance, defaults=defaults)
