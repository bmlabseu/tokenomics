"""Seed the default ladder for tenants that predate the rules engine.

The rule bodies are inlined rather than imported from `attribution.defaults`: a
data migration must reproduce the state at the time it was written, and a later
edit to the defaults must not silently rewrite history.
"""

from django.db import migrations

_IN_WINDOW = {"op": "equals", "source": "in_window", "value": "true"}
_SAME_REPO = {"op": "equals", "source": "repo_key", "value": {"target": "repo_key"}}

RULES = [
    {
        "name": "commit landed in the PR",
        "observation": "commit",
        "method": "commit_sha",
        "grade": "exact",
        "window_mode": "session",
        "conditions": {
            "op": "and",
            "of": [
                {"op": "equals", "source": "commit_sha", "value": {"target": "commit_sha"}},
                _IN_WINDOW,
            ],
        },
    },
    {
        "name": "session sat on the PR's head branch",
        "observation": "interval",
        "method": "branch",
        "grade": "inferred_strong",
        "window_mode": "observation",
        "conditions": {
            "op": "and",
            "of": [
                _SAME_REPO,
                {
                    "op": "equals",
                    "source": "branch",
                    "value": {"target": "branch"},
                    "transform": ["normalize"],
                },
                _IN_WINDOW,
            ],
        },
    },
    {
        "name": "session edited files the PR changed",
        "observation": "file_touch",
        "method": "file_overlap",
        "grade": "inferred_weak",
        "window_mode": "session",
        "conditions": {
            "op": "and",
            "of": [
                _SAME_REPO,
                {"op": "equals", "source": "path", "value": {"target": "path"}},
                _IN_WINDOW,
            ],
        },
    },
    {
        "name": "unallocated",
        "observation": "none",
        "method": "",
        "grade": "inferred_weak",
        "window_mode": "session",
        "conditions": {},
        "is_terminal": True,
        "bucket": "__unallocated__",
    },
]

LOOKBACK_SECONDS = 14 * 24 * 3600
GRACE_SECONDS = 3600


def seed(apps, schema_editor):
    Tenant = apps.get_model("tenants", "Tenant")
    RuleSet = apps.get_model("attribution", "AttributionRuleSet")
    Rule = apps.get_model("attribution", "AttributionRule")

    for tenant in Tenant.objects.all():
        if RuleSet.objects.filter(tenant=tenant).exists():
            continue
        ruleset = RuleSet.objects.create(
            tenant=tenant,
            version=1,
            effective_from=tenant.created_at,
            backfill_from=tenant.created_at.date(),
            note="Default ladder: commit SHA, then branch, then file overlap.",
        )
        Rule.objects.bulk_create(
            [
                Rule(
                    ruleset=ruleset,
                    position=position,
                    lookback_seconds=LOOKBACK_SECONDS,
                    grace_seconds=GRACE_SECONDS,
                    is_terminal=spec.get("is_terminal", False),
                    bucket=spec.get("bucket", ""),
                    **{k: v for k, v in spec.items() if k not in ("is_terminal", "bucket")},
                )
                for position, spec in enumerate(RULES)
            ]
        )


class Migration(migrations.Migration):
    dependencies = [("attribution", "0001_initial")]

    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
