"""Give every developer with a plan an opening history row.

Without this the history starts empty and every seat reads as unpriced the
moment seat_cost switches to reading it -- the totals would silently drop to
zero rather than fail, which is the worst way for a migration to be wrong.
"""

from django.db import migrations


def seed(apps, schema_editor):
    Developer = apps.get_model("tenants", "Developer")
    DeveloperPlan = apps.get_model("tenants", "DeveloperPlan")

    for developer in Developer.objects.exclude(billing_mode="unknown").iterator():
        if DeveloperPlan.objects.filter(developer=developer, valid_to__isnull=True).exists():
            continue
        # No observation date means we never learned when it started; the
        # developer's creation is the earliest we can honestly claim.
        DeveloperPlan.objects.create(
            tenant_id=developer.tenant_id,
            developer=developer,
            billing_mode=developer.billing_mode,
            plan=developer.billing_plan or "",
            source="vendor",
            valid_from=developer.billing_observed_at or developer.created_at,
        )


def unseed(apps, schema_editor):
    apps.get_model("tenants", "DeveloperPlan").objects.all().delete()


class Migration(migrations.Migration):
    dependencies = [("tenants", "0004_developerplan")]
    operations = [migrations.RunPython(seed, unseed)]
