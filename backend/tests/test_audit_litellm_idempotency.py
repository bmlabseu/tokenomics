"""Audit: is the LiteLLM connector really idempotent, and really our cost?

Overlapping polls must not move any total. The displayed figure must come from
our dated pricing table, and LiteLLM's own mutable float must reach exactly one
column. Agent rows must carry no branch, commit or developer identity -- and no
repo or PR beyond the one declared, never inferred, exception
(`repo_key`/`pr_number`; clickhouse/migrations/0027_agent_repo_linkage.sql).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from django.core.cache import cache
from django.db.models import Sum

from connectors import litellm
from connectors.litellm import AgentSpendRow
from pricing import lookup
from pricing.models import ModelPrice, TokenType
from tests import test_litellm as harness

pytestmark = pytest.mark.django_db

# Re-exported by name so pytest resolves them here too.
_no_pacing = harness._no_pacing
connection = harness.connection
priced = harness.priced
transport = harness.transport
_page = harness._page
_row = harness._row

NOON = datetime(2026, 6, 1, 12, tzinfo=UTC)


def _totals() -> dict:
    return AgentSpendRow.objects.aggregate(
        rows=Sum("total_tokens"),
        derived=Sum("cost_usd_derived_micros"),
        vendor=Sum("cost_usd_vendor_micros"),
        prompt=Sum("prompt_tokens"),
    )


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------


def test_three_overlapping_windows_never_move_a_total(transport, connection, priced):
    """Poll, then poll two windows that each re-cover the same request ids."""
    rows = [_row(request_id=f"r{n}", spend=0.01) for n in range(5)]

    transport((200, _page(rows)), (200, _page([])))
    litellm.poll(connection, now=NOON)
    after_first = _totals()

    for minutes in (5, 10):
        transport((200, _page(rows)), (200, _page([])))
        result = litellm.poll(connection, now=NOON + timedelta(minutes=minutes))
        assert result["seen"] == 5
        assert result["written"] == 0

    assert AgentSpendRow.objects.count() == 5
    assert _totals() == after_first


def test_a_row_repeated_inside_one_window_is_stored_once(transport, connection, priced):
    """The gateway can return the same request twice across page boundaries."""
    duplicated = [_row(request_id="r1"), _row(request_id="r1"), _row(request_id="r2")]
    transport((200, _page(duplicated)), (200, _page([])))

    result = litellm.poll(connection, now=NOON)

    assert result["seen"] == 3
    assert AgentSpendRow.objects.count() == 2
    assert AgentSpendRow.objects.filter(request_id="r1").count() == 1


def test_the_overlap_window_is_re_read_not_skipped(transport, connection, priced):
    """Idempotency is only worth having if the window actually overlaps."""
    transport((200, _page([])))
    litellm.poll(connection, now=NOON)

    recorder = transport((200, _page([])))
    litellm.poll(connection, now=NOON + timedelta(minutes=1))

    reread_from = datetime.fromisoformat(recorder.params["start_date"]).replace(tzinfo=UTC)
    assert reread_from == NOON - litellm.OVERLAP
    assert reread_from < NOON


def test_the_high_water_mark_does_not_advance_on_a_failed_poll(transport, connection):
    transport((200, _page([])))
    litellm.poll(connection, now=NOON)
    connection.refresh_from_db()

    transport((401, {"detail": "no"}))
    assert litellm.poll_tenant(connection.tenant_id)["status"] == "error"

    connection.refresh_from_db()
    assert connection.polled_through == NOON


# ---------------------------------------------------------------------------
# Cost: ours is derived, theirs only reconciles
# ---------------------------------------------------------------------------


def test_the_displayed_cost_follows_our_price_table_not_their_spend(tenant_a, priced):
    """Change only their `spend`; ours must not move. Change our price; it must."""
    litellm.store(tenant_a.pk, litellm.parse(_row(spend=0.01)))
    baseline = AgentSpendRow.objects.get().cost_usd_derived_micros

    litellm.store(tenant_a.pk, litellm.parse(_row(spend=99.0)))
    stored = AgentSpendRow.objects.get()
    assert stored.cost_usd_derived_micros == baseline
    assert stored.cost_usd_vendor_micros == 99_000_000

    ModelPrice.objects.filter(provider="openai", token_type=TokenType.INPUT).update(
        usd_micros_per_million_tokens=4_000_000
    )
    # `lookup.invalidate` only drops the per-process memo; the shared cache
    # entry has to go too or the edit is invisible for CACHE_TTL.
    cache.clear()
    lookup.invalidate()
    litellm.store(tenant_a.pk, litellm.parse(_row(request_id="r2", spend=0.01)))

    # 1000 input now at $4/MTok plus 500 output at $8/MTok.
    assert AgentSpendRow.objects.get(request_id="r2").cost_usd_derived_micros == 8_000
    assert baseline == 6_000


def test_their_spend_lands_in_exactly_one_column(tenant_a, priced):
    litellm.store(tenant_a.pk, litellm.parse(_row(spend=0.0123456)))
    stored = AgentSpendRow.objects.get()
    vendor = litellm.spend_to_micros(0.0123456)

    assert stored.cost_usd_vendor_micros == vendor
    carrying = [
        field.name
        for field in AgentSpendRow._meta.get_fields()
        if getattr(field, "attname", None) and getattr(stored, field.attname, None) == vendor
    ]
    assert carrying == ["cost_usd_vendor_micros"]


def test_a_missing_vendor_spend_is_null_not_zero(tenant_a, priced):
    litellm.store(tenant_a.pk, litellm.parse(_row(spend=None)))
    stored = AgentSpendRow.objects.get()

    assert stored.cost_usd_vendor_micros is None
    assert stored.delta_micros is None
    assert stored.cost_usd_derived_micros > 0


# ---------------------------------------------------------------------------
# The subject split (docs/subject-model.md)
# ---------------------------------------------------------------------------


def test_no_database_column_on_an_agent_row_names_a_repo_branch_or_pr():
    """Checked against real columns, so a renamed field cannot slip through.

    `repo_key`/`pr_number` are the one deliberate exception: a declared
    linkage a request is tagged with (`tokenomics.repo_key`/`tokenomics.pr_number`
    request-metadata tags -- `connectors.litellm.dimensions`), never an
    inferred one. Nothing else here is ever inferred for an agent request --
    not a branch, not a commit, not a developer identity -- and this still
    checks that.
    """
    columns = {
        field.column for field in AgentSpendRow._meta.get_fields() if hasattr(field, "column")
    }
    forbidden = ("repo", "branch", "pull_request", "pr_", "commit", "developer", "session_pr")
    declared = {"repo_key", "pr_number"}

    offenders = [
        column
        for column in columns
        if column not in declared and any(word in column for word in forbidden)
    ]
    assert offenders == []


def test_an_agent_row_carries_coverage_but_never_a_link_confidence(tenant_a, priced):
    """The doc is explicit: no faked confidence on the agent side."""
    litellm.store(tenant_a.pk, litellm.parse(_row()))
    stored = AgentSpendRow.objects.get()

    assert stored.subject_type == "agent"
    assert isinstance(stored.identity_coverage, bool)
    assert not hasattr(stored, "confidence")
    assert not hasattr(stored, "attribution")
