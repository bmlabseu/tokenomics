"""`POST /api/v1/ingest/quota` and `GET /api/v1/orgs/<slug>/quota`.

Authenticating a real GET request needs a real ClickHouse -- `QuotaView` runs
a `TenantQuery` -- so this borrows the throwaway-database harness
`test_analytics_clickhouse.py` already provides, the same way
`test_read_api_keys.py` does, rather than mocking the one thing a mock would
give false confidence about.

Tenant isolation for the GET route (404, never 403, for a caller with no
membership) is not re-tested here: `QuotaView` is mounted under
`<slug:tenant_slug>`, so `backend/tests/test_tenant_isolation.py`'s route
sweep already covers it automatically the moment the URLconf includes it --
that is the entire point of the sweep. `test_foreign_tenant_gets_404` below
is one direct assertion of the same fact, cheap insurance that the sweep's
own route-discovery did in fact pick this route up.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import clickhouse_connect
import pytest
from django.conf import settings

from accounts.models import Role
from analytics import guard
from tenants.models import IngestKey
from tests import test_analytics_clickhouse as harness

ch_conn = harness.ch_conn
ch_server = harness.ch_server
ch = harness.ch

INGEST_URL = "/api/v1/ingest/quota"

pytestmark = pytest.mark.django_db


def _record(**overrides) -> dict:
    now = datetime.now(UTC).timestamp()
    base = {
        "provider": "claude",
        "window_kind": "five_hour",
        "used": 42.0,
        "limit": 100.0,
        "resets_at": now + 3600,
        "captured_at": now,
        "source": "live",
    }
    base.update(overrides)
    return base


@pytest.fixture
def ingest_key(tenant_a):
    return IngestKey.issue(tenant_a, "quota-probe")[1]


def test_missing_key_is_401(client):
    response = client.post(INGEST_URL, data={"records": []}, content_type="application/json")
    assert response.status_code == 401
    assert response["WWW-Authenticate"] == 'Bearer realm="ingest"'


def test_bad_key_is_401(client, ingest_key):
    response = client.post(
        INGEST_URL,
        data={"records": []},
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {ingest_key[:-4]}xxxx",
    )
    assert response.status_code == 401


def test_revoked_key_is_rejected_immediately(client, tenant_a):
    from common import ingest_keys

    raw = IngestKey.issue(tenant_a, "quota-probe")[1]
    assert ingest_keys.resolve(raw) is not None  # prime the positive cache

    key = IngestKey.objects.get(key_hash=ingest_keys.fingerprint(raw))
    key.revoked_at = datetime.now(UTC)
    key.save(update_fields=["revoked_at"])
    ingest_keys.invalidate(key.key_hash)

    response = client.post(
        INGEST_URL,
        data={"records": []},
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw}",
    )
    assert response.status_code == 401


def test_records_must_be_a_list(client, ingest_key):
    response = client.post(
        INGEST_URL,
        data={"records": "not-a-list"},
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {ingest_key}",
    )
    assert response.status_code == 400


def test_too_many_records_is_413(client, ingest_key):
    from ingest.views import MAX_QUOTA_RECORDS_PER_REQUEST

    payload = {"records": [_record() for _ in range(MAX_QUOTA_RECORDS_PER_REQUEST + 1)]}
    response = client.post(
        INGEST_URL,
        data=payload,
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {ingest_key}",
    )
    assert response.status_code == 413


def test_one_bad_record_is_rejected_not_the_whole_batch(client, ingest_key, monkeypatch):
    # No live ClickHouse needed for this one: a batch that is entirely
    # rejected never reaches the insert path.
    monkeypatch.setattr("ingest.views._insert_quota_snapshot", lambda rows: None)

    payload = {
        "records": [
            _record(provider="claude"),
            _record(provider="not-a-real-vendor"),
            _record(window_kind="not-a-real-window"),
        ]
    }
    response = client.post(
        INGEST_URL,
        data=payload,
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {ingest_key}",
    )
    assert response.status_code == 202
    assert response.json() == {"accepted": 1, "rejected": 2}


def test_a_future_captured_at_is_rejected(client, ingest_key, monkeypatch):
    monkeypatch.setattr("ingest.views._insert_quota_snapshot", lambda rows: None)

    far_future = (datetime.now(UTC) + timedelta(days=3)).timestamp()
    payload = {"records": [_record(captured_at=far_future)]}
    response = client.post(
        INGEST_URL,
        data=payload,
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {ingest_key}",
    )
    assert response.status_code == 202
    assert response.json() == {"accepted": 0, "rejected": 1}


def test_a_reset_far_beyond_400_days_is_rejected(client, ingest_key, monkeypatch):
    monkeypatch.setattr("ingest.views._insert_quota_snapshot", lambda rows: None)

    absurd_reset = (datetime.now(UTC) + timedelta(days=1000)).timestamp()
    payload = {"records": [_record(resets_at=absurd_reset)]}
    response = client.post(
        INGEST_URL,
        data=payload,
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {ingest_key}",
    )
    assert response.status_code == 202
    assert response.json() == {"accepted": 0, "rejected": 1}


def test_insert_quota_snapshot_is_a_noop_for_an_empty_batch():
    from ingest.views import _insert_quota_snapshot

    # No ClickHouse client passed and none reachable at this address; if this
    # ever tried to write, it would raise rather than return quietly.
    _insert_quota_snapshot([])


def test_a_clickhouse_failure_is_503_with_retry_after(client, ingest_key, monkeypatch):
    def _boom(rows):
        raise RuntimeError("clickhouse is down")

    monkeypatch.setattr("ingest.views._insert_quota_snapshot", _boom)

    response = client.post(
        INGEST_URL,
        data={"records": [_record()]},
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {ingest_key}",
    )
    assert response.status_code == 503
    assert response["Retry-After"] == "30"


@pytest.mark.clickhouse
class TestAgainstRealClickHouse:
    @pytest.fixture(autouse=True)
    def _point_at_throwaway_database(self, ch, ch_conn, monkeypatch):
        """Every ClickHouse door this feature uses -- the ingest write via
        `analytics.ch.write_client` and the read via `TenantQuery` -- resolves
        `settings.CLICKHOUSE_DATABASE` when no database is passed explicitly,
        so pointing that one setting at the throwaway database routes both.
        """
        monkeypatch.setattr(settings, "CLICKHOUSE_DATABASE", ch.database)
        monkeypatch.setattr(
            guard, "_client", clickhouse_connect.get_client(**ch_conn, database=ch.database)
        )
        yield
        guard._client = None

    def test_records_land_and_are_readable_via_the_org_endpoint(
        self, client, ingest_key, tenant_a, make_user, make_member
    ):
        payload = {
            "records": [
                _record(provider="claude", window_kind="five_hour", used=10.0, limit=100.0),
                _record(
                    provider="kimi",
                    window_kind="credits",
                    used=30.0,
                    limit=500.0,
                    resets_at=None,
                ),
            ]
        }
        response = client.post(
            INGEST_URL,
            data=payload,
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {ingest_key}",
        )
        assert response.status_code == 202
        assert response.json() == {"accepted": 2, "rejected": 0}

        user = make_user("owner@acme.example")
        make_member(user, tenant_a, Role.OWNER)
        client.force_login(user)

        read = client.get(f"/api/v1/orgs/{tenant_a.slug}/quota")
        assert read.status_code == 200

        by_key = {(s["provider"], s["window_kind"]): s for s in read.json()["snapshots"]}
        claude = by_key[("claude", "five_hour")]
        assert claude["used"]["value"] == 10.0
        assert claude["used"]["unit"] == "percent"
        assert claude["limit"]["value"] == 100.0
        assert claude["source"] == "live"
        # Envelope invariant (CLAUDE.md #6): estimated/suppressed are always
        # present, and this feature never estimates or suppresses.
        assert claude["used"]["estimated"] is False
        assert claude["used"]["suppressed"] is False

        kimi = by_key[("kimi", "credits")]
        assert kimi["used"]["value"] == 30.0
        assert kimi["limit"]["value"] == 500.0
        assert kimi["used"]["unit"] == "credits"
        assert kimi["resets_at"] is None
        # No resets_at means no pace guard can fire -- see quota.pace.
        assert kimi["pace"] is None

    def test_replaying_the_same_window_does_not_duplicate(self, client, ingest_key, tenant_a):
        """A probe that re-syncs an unchanged window uploads the same
        (tenant, provider, window_kind, captured_at) tuple again;
        ReplacingMergeTree collapses it rather than doubling the row -- but
        only after a merge. The read side's own `argMax(..., ingested_at)`
        must therefore already be correct before any merge happens, which is
        what this pins."""
        captured_at = datetime.now(UTC).timestamp()
        for used in (10.0, 15.0):  # a second sync finds a slightly higher figure
            payload = {
                "records": [
                    _record(
                        provider="claude",
                        window_kind="five_hour",
                        used=used,
                        captured_at=captured_at,
                    )
                ]
            }
            response = client.post(
                INGEST_URL,
                data=payload,
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {ingest_key}",
            )
            assert response.status_code == 202

        from quota.queries import latest_snapshots

        snapshots = latest_snapshots(str(tenant_a.pk))
        matching = [s for s in snapshots if s["provider"] == "claude"]
        assert len(matching) == 1
        assert matching[0]["used"]["value"] == 15.0


def test_foreign_tenant_gets_404(client, user_b, tenant_a):
    """Same assertion `test_tenant_isolation.py`'s sweep makes automatically
    for every `<slug:tenant_slug>` route; this one is specific to `quota`."""
    client.force_login(user_b)
    response = client.get(f"/api/v1/orgs/{tenant_a.slug}/quota")
    assert response.status_code == 404
