"""Beat schedule and task registry must agree.

Six scheduled tasks did not exist and eleven registered tasks were never
scheduled. Neither raises at import; beat logs an error per tick and the work
silently never happens. That is how per-PR attribution — the product's core
claim — was built, tested and shipped without ever running.
"""

from __future__ import annotations

import pytest

from config.celery import UNIMPLEMENTED_SCHEDULES, app


@pytest.fixture(scope="module")
def registry() -> set[str]:
    app.loader.import_default_modules()
    return set(app.tasks)


@pytest.fixture(scope="module")
def scheduled() -> set[str]:
    return {entry["task"] for entry in app.conf.beat_schedule.values()}


def test_every_scheduled_task_is_registered(registry, scheduled):
    missing = sorted(scheduled - registry)
    assert not missing, (
        f"Beat schedules tasks that do not exist: {missing}. "
        "Beat logs an error per tick and the work never runs."
    )


def test_no_schedule_names_a_known_unimplemented_task(scheduled):
    """Guards the escape hatch: the list is documentation, not a parking bay."""
    parked = sorted(set(UNIMPLEMENTED_SCHEDULES) & scheduled)
    assert not parked, f"Scheduled despite being listed as unimplemented: {parked}"


def test_unimplemented_list_is_honest(registry):
    """If someone implements one, it should be scheduled and dropped from the list."""
    now_real = sorted(t for t in UNIMPLEMENTED_SCHEDULES if t in registry)
    assert not now_real, (
        f"These now exist but are still listed as unimplemented: {now_real}. "
        "Schedule them and remove them from UNIMPLEMENTED_SCHEDULES."
    )


def test_the_attribution_ladder_has_a_production_caller(registry, scheduled):
    """The whole product rests on link_pull_request actually being called.

    It has no direct caller outside tests, so the only thing standing between
    'the ladder works' and 'the ladder runs' is this scheduled task.
    """
    task = "vcs.tasks.relink_recent_pull_requests"
    assert task in registry, "The relink task does not exist"
    assert task in scheduled, "Nothing calls link_pull_request in production"

    import inspect

    from vcs import tasks

    source = inspect.getsource(tasks.relink_recent_pull_requests)
    assert "link_pull_request" in source, (
        "The relink task no longer calls link_pull_request, so SessionPRLink "
        "stays empty and agg_pr_daily reports nothing."
    )


@pytest.mark.parametrize(
    "task",
    [
        "connectors.litellm.poll_all_tenants",
        "attribution.tasks.mirror_attribution_runs",
        "identity.tasks.mirror_accounts",
        "identity.tasks.mirror_enrollments",
        "vcs.tasks.mirror_pr_links",
        "ingest.tasks.mirror_session_intervals",
    ],
)
def test_mirrors_and_pollers_are_scheduled(scheduled, task):
    """A mirror that never runs leaves ClickHouse dimensions permanently empty,
    which shows up as an unattributed dashboard rather than as an error."""
    assert task in scheduled, f"{task} exists but nothing schedules it"
