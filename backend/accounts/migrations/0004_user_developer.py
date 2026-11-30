# The login account's link to the measured developer.
#
# `accounts.User` is the person who signs in. `tenants.Developer` is someone
# whose usage we measure. Most developers never log in, so the link is
# nullable and late: it is filled by identity resolution when an email already
# in the spine matches a login, and it exists to give a member a GDPR
# self-access route to their own measured data even under a team-only policy.
#
# Referred to from analytics.queries.Scope.self_developer_id, which encodes
# "a member can always see their own data" as a separate axis from
# individuals_allowed. Until this column existed the field was an honest
# placeholder; from this migration it is a real edge.

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0003_user_email_verified_at_alter_membership_source"),
        ("tenants", "0010_datapolicy_fact_retention_days"),
    ]

    operations = [
        migrations.AddField(
            model_name="user",
            name="developer",
            field=models.OneToOneField(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="login_user",
                to="tenants.developer",
            ),
        ),
    ]
