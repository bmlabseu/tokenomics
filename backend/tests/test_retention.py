"""Per-tenant retention: the manifest, the arithmetic, and the refusal.

The claim being defended is narrow and easy to lose: a retention figure the
product displays has to be the one the data actually obeys. Two ways that goes
wrong, and both are silent.

A policy longer than the table's TTL is a promise the storage layer overrides,
so it is refused rather than stored. A manifest that drifts from the migrations
deletes on the wrong boundary, so the SQL is read and compared rather than
trusted.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from accounts.models import Role
from analytics.guard import TenantQuery, UnscopedQuery
from tenants import retention
from tenants.models import DataPolicy

MIGRATIONS = Path(__file__).resolve().parents[2] / "clickhouse" / "migrations"

POLICY_URL = "/api/v1/orgs/acme/settings/policy"


def ttl_days_by_table() -> dict[str, int]:
    """Every `CREATE TABLE ... TTL <col> + INTERVAL n DAY` the schema declares."""
    sql = "\n".join(p.read_text() for p in sorted(MIGRATIONS.glob("*.sql")))
    found = {}
    for block in re.finditer(
        r"CREATE TABLE IF NOT EXISTS tokenomics\.(\w+)(.*?)(?=CREATE |\Z)", sql, re.S
    ):
        ttl = re.search(r"\nTTL\s+\w+\(?(\w*)\)?\s*\+\s*INTERVAL\s+(\d+)\s+DAY", block.group(2))
        if ttl:
            found[block.group(1)] = int(ttl.group(2))
    return found


# --- the manifest must not drift from the schema ---------------------------


def test_every_governed_table_exists_with_the_ceiling_we_claim():
    """Two statements of one fact, in two languages that never meet.

    A ceiling that drifts above the real TTL deletes nothing and the policy is
    decorative; one that drifts below deletes rows a customer was promised.
    Neither shows up as an error, which is why this reads the SQL.
    """
    declared = ttl_days_by_table()

    for entry in retention.RETAINED:
        assert entry.table in declared, f"{entry.table} has no TTL in the shipped schema"
        assert entry.ceiling_days == declared[entry.table], (
            f"{entry.table}: manifest says {entry.ceiling_days}, schema says "
            f"{declared[entry.table]}"
        )


def test_no_table_with_a_ttl_is_left_ungoverned():
    """A new table with a TTL is a new retention promise nobody is keeping.

    Fails when someone adds one without deciding which policy field owns it,
    which is the moment the decision is cheap.
    """
    ungoverned = set(ttl_days_by_table()) - {entry.table for entry in retention.RETAINED}

    assert not ungoverned, f"tables with a TTL and no policy field: {sorted(ungoverned)}"


# --- the arithmetic ---------------------------------------------------------


def test_the_defaults_delete_nothing():
    """The only safe resting state for a job that destroys data.

    Every default equals its ceiling, so switching this on changes nothing
    anywhere until somebody deliberately shortens a number.
    """
    assert retention.due(DataPolicy()) == []


def test_a_shortened_policy_selects_only_the_tables_it_governs():
    policy = DataPolicy(raw_event_retention_days=30)

    tables = {entry.table for entry, _ in retention.due(policy)}

    assert tables == {"event_raw", "metric_raw"}


def test_a_policy_equal_to_the_ceiling_is_left_to_the_ttl():
    """Issuing a mutation to delete rows already on their way out is cost for nothing."""
    ceiling = retention.MAX_DAYS["raw_event_retention_days"]

    assert retention.due(DataPolicy(raw_event_retention_days=ceiling)) == []


def test_each_grain_is_governed_separately():
    policy = DataPolicy(fact_retention_days=30)

    tables = {entry.table for entry, _ in retention.due(policy)}

    assert tables == {"fact_api_request", "fact_tool_result", "fact_tool_decision"}
    assert "event_raw" not in tables, "shortening facts must not shorten the audit trail"


@pytest.mark.parametrize(
    ("column_type", "expected"),
    [("Date", date), ("DateTime", datetime)],
)
def test_the_cutoff_matches_the_column_type(column_type, expected):
    """A Date column compared against a DateTime casts silently and the
    boundary moves by up to a day -- wrong in a way nobody notices."""
    entry = retention.Retained("t", "c", column_type, 90, "raw_event_retention_days")

    cutoff = retention.cutoff_for(entry, 30, now=datetime(2026, 8, 20, 12, tzinfo=UTC))

    assert type(cutoff) is expected


def test_the_cutoff_is_the_policy_and_not_the_ceiling():
    entry = retention.RETAINED[0]

    cutoff = retention.cutoff_for(entry, 30, now=datetime(2026, 8, 20, tzinfo=UTC))

    assert cutoff == datetime(2026, 7, 21, tzinfo=UTC)


# --- the statement ----------------------------------------------------------


def test_every_delete_is_tenant_scoped():
    """An unscoped SELECT returns the wrong rows. An unscoped DELETE destroys
    another tenant's, which is why this reuses the read path's own check."""
    for entry in retention.RETAINED:
        TenantQuery._assert_scoped(retention.delete_statement(entry, "tokenomics"))


def test_the_guard_would_catch_an_unscoped_delete():
    """The check above only means something if it can fail."""
    with pytest.raises(UnscopedQuery):
        TenantQuery._assert_scoped("ALTER TABLE tokenomics.event_raw DELETE WHERE ts < now()")


def test_the_cutoff_binds_rather_than_interpolating():
    sql = retention.delete_statement(retention.RETAINED[0], "tokenomics")

    assert "{cutoff:DateTime}" in sql
    assert "{tenant_id:String}" in sql


# --- the refusal ------------------------------------------------------------


def test_the_ceiling_is_the_shortest_table_it_governs():
    assert retention.MAX_DAYS["raw_event_retention_days"] == 90
    assert retention.MAX_DAYS["fact_retention_days"] == 400
    # agg_ingest_hourly keeps 400 days while the daily rollups keep 1095, and
    # the promise has to hold for every table the field governs.
    assert retention.MAX_DAYS["rollup_retention_days"] == 400


@pytest.mark.django_db
class TestPolicyRefusesWhatItCannotKeep:
    @pytest.fixture
    def owner(self, client, make_user, make_member, tenant_a):
        user = make_user("owner@acme.example")
        make_member(user, tenant_a, Role.OWNER)
        client.force_login(user)
        return user

    def test_a_retention_longer_than_the_table_is_refused(self, client, owner):
        """Stored, it would be a number the product displays and the data ignores."""
        response = client.patch(
            POLICY_URL,
            data={"raw_event_retention_days": 365},
            content_type="application/json",
        )

        assert response.status_code == 400
        assert "raw_event_retention_days" in response.json()

    def test_a_shorter_retention_is_accepted(self, client, owner, tenant_a):
        response = client.patch(
            POLICY_URL,
            data={"raw_event_retention_days": 30},
            content_type="application/json",
        )

        assert response.status_code == 200
        tenant_a.policy.refresh_from_db()
        assert tenant_a.policy.raw_event_retention_days == 30

    def test_the_ceiling_itself_is_accepted(self, client, owner):
        response = client.patch(
            POLICY_URL,
            data={"raw_event_retention_days": retention.MAX_DAYS["raw_event_retention_days"]},
            content_type="application/json",
        )

        assert response.status_code == 200


# --- the schedule -----------------------------------------------------------


def test_the_job_is_scheduled_and_no_longer_declared_unbuilt():
    from config.celery import UNIMPLEMENTED_SCHEDULES, app

    scheduled = {entry["task"] for entry in app.conf.beat_schedule.values()}

    assert "tenants.tasks.enforce_retention" in scheduled
    assert "tenants.tasks.enforce_retention" not in UNIMPLEMENTED_SCHEDULES


def test_the_task_is_registered_under_the_name_beat_calls():
    from tenants.tasks import enforce_retention

    assert enforce_retention.name == "tenants.tasks.enforce_retention"
