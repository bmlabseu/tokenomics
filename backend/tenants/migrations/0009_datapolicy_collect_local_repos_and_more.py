"""The repository filter, off for new organisations and on for existing ones.

The new default is deliberately not applied to tenants that already exist. A
customer running today is collecting every repository their developers open,
and a deploy that silently narrows that changes every repository panel they
look at tomorrow -- fewer rows, lower totals, no explanation anywhere. That is
the class of change this codebase exists to avoid making by accident.

So: existing tenants keep collecting exactly what they collect now, and an
owner turns it off deliberately, having seen what it does. New tenants get the
safer default because there is no history for it to restate.
"""

import django.contrib.postgres.fields
from django.db import migrations, models


def keep_current_behaviour(apps, schema_editor):
    apps.get_model("tenants", "DataPolicy").objects.update(
        collect_local_repos=True, collect_unknown_repos=True
    )


def noop(apps, schema_editor):
    """Nothing to undo: the columns go with the fields."""


class Migration(migrations.Migration):

    dependencies = [
        ("tenants", "0008_developer_avatar_url"),
    ]

    operations = [
        migrations.AddField(
            model_name="datapolicy",
            name="collect_local_repos",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="datapolicy",
            name="collect_unknown_repos",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="datapolicy",
            name="repo_allow",
            field=django.contrib.postgres.fields.ArrayField(
                base_field=models.CharField(max_length=255),
                blank=True,
                default=list,
                size=None,
            ),
        ),
        migrations.RunPython(keep_current_behaviour, noop),
    ]
