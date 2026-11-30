"""Overlap protection for the per-tenant rollup rebuild.

`analytics.tasks.rebuild` does DELETE-then-INSERT per table with no lock of
its own; two overlapping runs for the same tenant interleaving those
statements can leave a rollup table mid-window with neither run's data, or
double-count it if one run's INSERT lands after the other's DELETE.
`rollup_pr_daily` takes a per-tenant Redis lock around each call instead of
`ALTER TABLE ... REPLACE PARTITION` -- see `rebuild`'s own docstring for why
partitioning by month with no tenant in the key rules that out. This does not
need a real ClickHouse: `rebuild` itself is stubbed, because what is under
test is purely whether it gets called at all while the lock is held.
"""

from __future__ import annotations

import redis
from django.conf import settings

from analytics import tasks
from tenants.models import Tenant


def test_a_tenant_with_the_rebuild_lock_already_held_is_skipped_this_cycle(db, monkeypatch):
    tenant = Tenant.objects.create(slug="acme-rollup-lock", name="Acme")
    calls: list[str] = []

    monkeypatch.setattr(tasks, "write_client", lambda **kwargs: object())
    monkeypatch.setattr(
        tasks, "rebuild", lambda ch, tenant_id, start, end, database=None: calls.append(tenant_id)
    )

    held = redis.from_url(settings.REDIS_URL).lock(
        f"rollup:rebuild:{tenant.pk}", timeout=60, blocking_timeout=0
    )
    assert held.acquire(blocking=False)
    try:
        processed = tasks.rollup_pr_daily()
    finally:
        held.release()

    assert calls == []
    assert processed == 0


def test_a_tenant_with_no_lock_held_is_rebuilt_normally(db, monkeypatch):
    tenant = Tenant.objects.create(slug="acme-rollup-unlocked", name="Acme")
    calls: list[str] = []

    monkeypatch.setattr(tasks, "write_client", lambda **kwargs: object())
    monkeypatch.setattr(
        tasks, "rebuild", lambda ch, tenant_id, start, end, database=None: calls.append(tenant_id)
    )

    processed = tasks.rollup_pr_daily()

    assert calls == [str(tenant.pk)]
    assert processed == 1
