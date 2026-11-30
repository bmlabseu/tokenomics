"""The default rule set: today's hardcoded ladder, expressed as data.

Changing anything here changes every tenant's numbers, so the ladder tests in
`backend/tests/` are the proof that this reproduces the Python it replaced.
"""

from __future__ import annotations

from attribution.models import AttributionRule, AttributionRuleSet, Grade, build_ruleset
from tenants.models import Tenant

_IN_WINDOW = {"op": "equals", "source": "in_window", "value": "true"}
_SAME_REPO = {"op": "equals", "source": "repo_key", "value": {"target": "repo_key"}}

DEFAULT_RULES = [
    {
        "name": "commit landed in the PR",
        "observation": AttributionRule.Observation.COMMIT,
        "method": "commit_sha",
        "grade": Grade.EXACT,
        "window_mode": AttributionRule.WindowMode.SESSION,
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
        "observation": AttributionRule.Observation.INTERVAL,
        "method": "branch",
        "grade": Grade.INFERRED_STRONG,
        "window_mode": AttributionRule.WindowMode.OBSERVATION,
        "conditions": {
            "op": "and",
            "of": [
                _SAME_REPO,
                # `normalize` strips refs/heads/ and origin/ so a hook that
                # recorded the fully qualified ref still matches the PR's plain
                # branch name -- the transform the hardcoded ladder lacked.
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
        "observation": AttributionRule.Observation.FILE_TOUCH,
        "method": "file_overlap",
        "grade": Grade.INFERRED_WEAK,
        "window_mode": AttributionRule.WindowMode.SESSION,
        "conditions": {
            "op": "and",
            "of": [
                _SAME_REPO,
                {"op": "equals", "source": "path", "value": {"target": "path"}},
                _IN_WINDOW,
            ],
        },
    },
]


def ensure_default_ruleset(tenant: Tenant) -> AttributionRuleSet:
    existing = AttributionRuleSet.objects.filter(tenant=tenant).order_by("version").first()
    if existing is not None:
        return existing
    return build_ruleset(
        tenant,
        DEFAULT_RULES,
        effective_from=tenant.created_at,
        backfill_from=tenant.created_at.date(),
        note="Default ladder: commit SHA, then branch, then file overlap.",
    )


def seed_all_tenants() -> int:
    return sum(ensure_default_ruleset(tenant) is not None for tenant in Tenant.objects.all())
