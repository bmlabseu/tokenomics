"""Versioning, effective dating, and immutable monthly close."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from attribution.defaults import DEFAULT_RULES
from attribution.models import (
    AttributionRuleSet,
    AttributionRun,
    ClosedPeriod,
    Immutable,
    PeriodClosed,
    Restatement,
)
from attribution.periods import (
    Correction,
    SnapshotRow,
    close_period,
    digest,
    ledger_total_micros,
    restate,
)
from ingest.models import Session, SessionCommit
from vcs.matching import link_pull_request
from vcs.models import PullRequest, Repository, SessionPRLink

pytestmark = pytest.mark.django_db

REPO = "github.com/acme/app"
MARCH = datetime(2026, 3, 1, tzinfo=UTC)
APRIL = datetime(2026, 4, 1, tzinfo=UTC)


def _rows(cost=1_000_000):
    return [
        SnapshotRow("", REPO, 42, "dev-1", "platform", 10, cost, 100, 50, 0, 0),
        SnapshotRow("__unallocated__", "", 0, "dev-2", "platform", 4, 250_000, 40, 20, 0, 0),
    ]


@pytest.fixture
def versions(tenant_a):
    """v1 seeded at tenant creation, v2 from March, v3 from April."""
    first = AttributionRuleSet.effective(tenant_a)
    second = first.derive(DEFAULT_RULES[:1], effective_from=MARCH, note="commit only")
    third = second.derive(DEFAULT_RULES[:2], effective_from=APRIL, note="commit and branch")
    return first, second, third


# ---------------------------------------------------------------------------
# Effective dating
# ---------------------------------------------------------------------------


def test_effective_version_is_the_one_in_force_at_that_moment(tenant_a, versions):
    _, second, third = versions

    assert AttributionRuleSet.effective(tenant_a, MARCH + timedelta(days=14)) == second
    assert AttributionRuleSet.effective(tenant_a, APRIL + timedelta(days=14)) == third


def test_a_back_dated_version_does_not_outrank_a_later_effective_one(tenant_a):
    """Version numbers are creation order; effective_from is what is in force.

    v2 from February, then v3 back-dated to January: in March, v2 is in force.
    Ordering by version alone makes v3 win everywhere after January, which
    re-attributes February and March to rules that were never in force then.
    """
    january = datetime(2026, 1, 1, tzinfo=UTC)
    february = datetime(2026, 2, 1, tzinfo=UTC)
    first = AttributionRuleSet.effective(tenant_a)
    second = first.derive(DEFAULT_RULES[:1], effective_from=february, note="v2, from Feb")
    third = second.derive(DEFAULT_RULES[:2], effective_from=january, note="v3, back-dated to Jan")

    assert AttributionRuleSet.effective(tenant_a, january + timedelta(days=10)) == third
    assert AttributionRuleSet.effective(tenant_a, MARCH + timedelta(days=10)) == second


def test_reattributing_a_past_pr_uses_the_version_effective_then(tenant_a, versions):
    _, second, _ = versions
    repository = Repository.objects.create(tenant=tenant_a, repo_key=REPO)
    pr = PullRequest.objects.create(
        external_id="PR_fixture",
        tenant=tenant_a,
        repository=repository,
        number=7,
        head_branch="feature/a",
        base_branch="main",
        state=PullRequest.State.MERGED,
        opened_at=MARCH + timedelta(days=9),
        merged_at=MARCH + timedelta(days=10),
        commit_shas=["abc123"],
    )
    session = Session.objects.create(
        tenant=tenant_a,
        session_id="sess-march",
        started_at=MARCH + timedelta(days=9),
        last_seen_at=MARCH + timedelta(days=9, hours=2),
    )
    SessionCommit.objects.create(
        tenant=tenant_a,
        session=session,
        repo_key=REPO,
        sha="abc123",
        observed_at=MARCH + timedelta(days=9, hours=1),
    )

    assert link_pull_request(pr) == 1
    assert AttributionRun.objects.get().ruleset_version == second.version
    assert SessionPRLink.objects.get().method == SessionPRLink.Method.COMMIT_SHA


def test_an_explicit_override_wins_over_effective_dating(tenant_a, versions):
    _, _, third = versions
    repository = Repository.objects.create(tenant=tenant_a, repo_key=REPO)
    pr = PullRequest.objects.create(
        external_id="PR_fixture",
        tenant=tenant_a,
        repository=repository,
        number=8,
        head_branch="feature/a",
        base_branch="main",
        state=PullRequest.State.OPEN,
        opened_at=MARCH + timedelta(days=9),
    )

    link_pull_request(pr, ruleset=third)
    assert AttributionRun.objects.get().ruleset_version == third.version


# ---------------------------------------------------------------------------
# Backfill window
# ---------------------------------------------------------------------------


def test_a_new_version_reapplies_to_the_current_period_only_by_default(tenant_a):
    ruleset = AttributionRuleSet.effective(tenant_a).derive(
        DEFAULT_RULES[:1], effective_from=APRIL + timedelta(days=10)
    )
    assert ruleset.backfill_from == APRIL.date()


def test_an_explicit_backfill_window_is_honoured(tenant_a):
    ruleset = AttributionRuleSet.effective(tenant_a).derive(
        DEFAULT_RULES[:1],
        effective_from=APRIL + timedelta(days=10),
        backfill_from=MARCH.date(),
    )
    start, _ = ruleset.reapply_range(today=APRIL.date() + timedelta(days=10))
    assert start == MARCH.date()


def test_backfill_cannot_reach_into_a_closed_period(tenant_a):
    close_period(tenant_a, MARCH.date(), facts=_rows())
    ruleset = AttributionRuleSet.effective(tenant_a).derive(
        DEFAULT_RULES[:1],
        effective_from=APRIL + timedelta(days=10),
        backfill_from=MARCH.date(),
    )

    start, _ = ruleset.reapply_range(today=APRIL.date() + timedelta(days=10))
    # March is signed off. A new rule version can restate it, never rewrite it.
    assert start == APRIL.date()


# ---------------------------------------------------------------------------
# Close
# ---------------------------------------------------------------------------


def test_close_snapshots_the_facts_and_the_ruleset_version(tenant_a, versions):
    _, second, _ = versions
    closed = close_period(tenant_a, MARCH.date(), facts=_rows())

    assert closed.ruleset_version == second.version
    assert closed.row_count == 2
    assert closed.cost_usd_derived_micros == 1_250_000
    assert closed.fact_digest == digest(_rows())


def test_a_closed_period_cannot_be_reclosed_or_mutated(tenant_a):
    closed = close_period(tenant_a, MARCH.date(), facts=_rows())

    with pytest.raises(PeriodClosed):
        close_period(tenant_a, MARCH.date(), facts=_rows(cost=999))

    closed.cost_usd_derived_micros = 0
    with pytest.raises(Immutable):
        closed.save()
    with pytest.raises(Immutable):
        closed.delete()


def test_the_digest_changes_when_the_facts_do():
    assert digest(_rows()) != digest(_rows(cost=1_000_001))


# ---------------------------------------------------------------------------
# Corrections
# ---------------------------------------------------------------------------


def test_a_correction_appends_a_reversal_and_a_reentry(tenant_a):
    closed = close_period(tenant_a, MARCH.date(), facts=_rows())

    legs = restate(
        tenant_a,
        MARCH.date(),
        [Correction(from_micros=1_000_000, to_micros=900_000, repo_key=REPO, pr_number=42)],
        reason="duplicate session removed",
    )

    assert [leg.kind for leg in legs] == [Restatement.Kind.REVERSAL, Restatement.Kind.REENTRY]
    assert [leg.amount_micros for leg in legs] == [-1_000_000, 900_000]
    # The two legs of one correction are shown as a pair.
    assert len({leg.batch for leg in legs}) == 1

    closed.refresh_from_db()
    # The signed-off number is untouched; the correction sits beside it.
    assert closed.cost_usd_derived_micros == 1_250_000
    assert closed.fact_digest == digest(_rows())
    assert ledger_total_micros(closed) == 1_150_000


def test_restatements_are_append_only_and_sequenced(tenant_a):
    closed = close_period(tenant_a, MARCH.date(), facts=_rows())
    restate(tenant_a, MARCH.date(), [Correction(100, 200)], reason="one")
    restate(tenant_a, MARCH.date(), [Correction(300, 400)], reason="two")

    seqs = list(
        Restatement.objects.filter(closed_period=closed)
        .values_list("seq", flat=True)
        .order_by("seq")
    )
    assert seqs == [1, 2, 3, 4]

    leg = Restatement.objects.first()
    leg.amount_micros = 0
    with pytest.raises(Immutable):
        leg.save()


def test_an_open_period_is_corrected_by_re_attributing_not_by_restating(tenant_a):
    with pytest.raises(ValueError, match="not closed"):
        restate(tenant_a, MARCH.date(), [Correction(1, 2)], reason="no")


def test_closing_is_per_tenant(tenant_a, tenant_b):
    close_period(tenant_a, MARCH.date(), facts=_rows())
    close_period(tenant_b, MARCH.date(), facts=_rows())
    assert ClosedPeriod.objects.count() == 2
