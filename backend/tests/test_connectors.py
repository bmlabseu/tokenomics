"""Anthropic connectors, against a mock transport. No network anywhere here."""

from __future__ import annotations

import functools
import json
from datetime import date, timedelta
from io import StringIO

import httpx
import pytest
from cryptography.fernet import Fernet
from django.core.cache import cache
from django.core.management import call_command

from connectors import anthropic_admin, anthropic_enterprise, tasks
from connectors.anthropic_enterprise import CursorExpired
from connectors.detect import detect_connector
from connectors.models import ConnectorActorDay, Source
from connectors.retry import AuthFailed, ConnectorError, NotEntitled
from connectors.secrets import encrypt
from pricing import lookup
from tenants.models import AnthropicConnection

FERNET_KEY = Fernet.generate_key().decode()

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _no_pacing(monkeypatch, settings):
    """Strip the rate limiter and backoff sleeps: they are tested separately."""
    settings.CRYPTOGRAPHY_KEYS = [FERNET_KEY]
    monkeypatch.setattr(anthropic_admin, "acquire", lambda *a, **k: None)
    monkeypatch.setattr(anthropic_enterprise, "acquire", lambda *a, **k: None)
    monkeypatch.setattr("connectors.retry._sleep", lambda *a, **k: None)
    cache.clear()
    lookup.invalidate()
    yield
    cache.clear()
    lookup.invalidate()


class Recorder:
    """Captures every request and replays a scripted list of responses."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status, body = self.responses.pop(0) if self.responses else (200, {"data": []})
        return httpx.Response(status, json=body, request=request)

    @property
    def params(self) -> httpx.QueryParams:
        return self.requests[-1].url.params

    def all_params(self, key: str) -> list[list[str]]:
        return [req.url.params.get_list(key) for req in self.requests]


@pytest.fixture
def transport(monkeypatch):
    def _install(*responses) -> Recorder:
        recorder = Recorder(responses)
        client = functools.partial(
            httpx.Client, transport=httpx.MockTransport(recorder), timeout=5.0
        )
        monkeypatch.setattr(httpx, "Client", client)
        return recorder

    return _install


# ---------------------------------------------------------------------------
# Admin API
# ---------------------------------------------------------------------------

ADMIN_DAY = {
    "data": [
        {
            "date": "2026-06-01",
            "actor": {"email_address": "dev@acme.example"},
            "organization_id": "org_1",
            "customer_type": "api",
            "core_metrics": {
                "num_sessions": 4,
                "lines_of_code": {"added": 120, "removed": 30},
                "commits_by_claude_code": 3,
                "pull_requests_by_claude_code": 1,
            },
            "model_breakdown": [
                {
                    "model": "claude-opus-4-5-20251101",
                    "tokens": {
                        "input": 45230,
                        "output": 12450,
                        "cache_creation": 2340,
                        "cache_read": 8790,
                    },
                    "estimated_cost": {"amount": 186, "currency": "USD"},
                }
            ],
        }
    ],
    "has_more": False,
}


class TestAdminApi:
    def test_authenticates_with_x_api_key(self, transport):
        recorder = transport((200, ADMIN_DAY))

        anthropic_admin.fetch_day("sk-ant-admin01-abc", date(2026, 6, 1))

        headers = recorder.requests[0].headers
        assert headers["x-api-key"] == "sk-ant-admin01-abc"
        assert headers["anthropic-version"] == "2023-06-01"
        assert "authorization" not in headers

    def test_requests_one_day_at_the_documented_page_size(self, transport):
        recorder = transport((200, ADMIN_DAY))

        anthropic_admin.fetch_day("k", date(2026, 6, 1))

        assert recorder.params["starting_at"] == "2026-06-01"
        assert recorder.params["limit"] == "1000"

    def test_estimated_cost_is_cents(self, transport):
        """186 cents is $1.86, which is 1_860_000 micros."""
        transport((200, ADMIN_DAY))

        [actor_day] = anthropic_admin.fetch_day("k", date(2026, 6, 1))

        assert actor_day.models[0].cost_usd_micros == 1_860_000
        assert actor_day.cost_usd_micros == 1_860_000

    def test_fractional_cents_do_not_go_through_a_float(self):
        assert anthropic_admin.cents_to_micros("0.07") == 700
        assert anthropic_admin.cents_to_micros(123.45) == 1_234_500
        assert anthropic_admin.cents_to_micros(None) == 0

    def test_parses_the_actor_and_core_metrics(self, transport):
        transport((200, ADMIN_DAY))

        [actor_day] = anthropic_admin.fetch_day("k", date(2026, 6, 1))

        assert actor_day.actor_email == "dev@acme.example"
        assert actor_day.day == date(2026, 6, 1)
        assert (actor_day.sessions, actor_day.commits, actor_day.pull_requests) == (4, 3, 1)

    def test_follows_pagination(self, transport):
        page_one = {**ADMIN_DAY, "has_more": True, "next_page": "page_2"}
        recorder = transport((200, page_one), (200, ADMIN_DAY))

        rows = anthropic_admin.fetch_day("k", date(2026, 6, 1))

        assert len(rows) == 2
        assert "page" not in recorder.requests[0].url.params
        assert recorder.requests[1].url.params["page"] == "page_2"

    def test_stops_when_next_page_is_missing_despite_has_more(self, transport):
        transport((200, {**ADMIN_DAY, "has_more": True}))

        assert len(anthropic_admin.fetch_day("k", date(2026, 6, 1))) == 1

    def test_rejected_key_raises_auth_failed(self, transport):
        transport((401, {"error": "unauthorized"}))

        with pytest.raises(AuthFailed):
            anthropic_admin.fetch_day("k", date(2026, 6, 1))

    def test_missing_entitlement_raises_not_entitled(self, transport):
        transport((404, {"error": "not found"}))

        with pytest.raises(NotEntitled):
            anthropic_admin.fetch_day("k", date(2026, 6, 1))

    def test_retries_a_429(self, transport):
        recorder = transport((429, {}), (200, ADMIN_DAY))

        rows = anthropic_admin.fetch_day("k", date(2026, 6, 1))

        assert len(rows) == 1
        assert len(recorder.requests) == 2

    def test_gives_up_after_repeated_server_errors(self, transport):
        transport(*[(503, {})] * 5)

        with pytest.raises(ConnectorError):
            anthropic_admin.fetch_day("k", date(2026, 6, 1))

    def test_probe_is_false_when_the_org_reports_nothing(self, transport):
        """A subscription org authenticates fine and returns an empty list forever."""
        transport(*[(200, {"data": [], "has_more": False})] * 7)

        assert anthropic_admin.probe("k", days=7) is False

    def test_probe_is_true_on_the_first_day_with_data(self, transport):
        transport((200, ADMIN_DAY))

        assert anthropic_admin.probe("k", days=7) is True

    def test_sync_range_survives_one_bad_day(self, transport):
        transport((200, ADMIN_DAY), (500, {}), (500, {}), (500, {}), (500, {}), (500, {}))

        rows = list(anthropic_admin.sync_range("k", date(2026, 6, 1), date(2026, 6, 2)))

        assert len(rows) == 1

    def test_sync_range_aborts_on_a_credential_problem(self, transport):
        transport((403, {}))

        with pytest.raises(AuthFailed):
            list(anthropic_admin.sync_range("k", date(2026, 6, 1), date(2026, 6, 30)))


# ---------------------------------------------------------------------------
# Enterprise Analytics API
# ---------------------------------------------------------------------------

COST_PAGE = {
    "data": [
        {
            "actor": {"type": "user_actor", "user_id": "user_1", "email": "dev@acme.example"},
            "amount": "41280.000000",
            "list_amount": "41280.000000",
            "currency": "USD",
            "model": "claude-opus-4-5-20251101",
            "starting_at": "2026-06-01T00:00:00Z",
        }
    ],
    "data_refreshed_at": "2026-06-15T08:00:00Z",
    "has_more": False,
    "next_page": None,
}

USAGE_PAGE = {
    "data": [
        {
            "actor": {"type": "user_actor", "user_id": "user_1", "email": "dev@acme.example"},
            "model": "claude-opus-4-5-20251101",
            "starting_at": "2026-06-01T00:00:00Z",
            "uncached_input_tokens": 1_000_000,
            "cache_read_input_tokens": 500_000,
            "cache_creation": {
                "ephemeral_5m_input_tokens": 200_000,
                "ephemeral_1h_input_tokens": 100_000,
            },
            "output_tokens": 250_000,
        }
    ],
    "data_refreshed_at": "2026-06-15T08:00:00Z",
    "has_more": False,
}


class TestEnterpriseRequest:
    def test_uses_the_analytics_base_and_key(self, transport):
        recorder = transport((200, COST_PAGE))

        anthropic_enterprise.user_cost_report(
            "sk-ant-analytics", 1, date(2026, 6, 1), date(2026, 6, 3)
        )

        request = recorder.requests[0]
        assert str(request.url).startswith(
            "https://api.anthropic.com/v1/organizations/analytics/user_cost_report"
        )
        assert request.headers["x-api-key"] == "sk-ant-analytics"
        assert request.headers["anthropic-version"] == "2023-06-01"

    def test_ending_at_is_exclusive(self, transport):
        recorder = transport((200, COST_PAGE))

        anthropic_enterprise.user_cost_report("k", 1, date(2026, 6, 1), date(2026, 6, 3))

        assert recorder.params["starting_at"] == "2026-06-01T00:00:00Z"
        # The last day requested must be inside the window, so ending_at is the
        # day after it.
        assert recorder.params["ending_at"] == "2026-06-04T00:00:00Z"

    def test_uses_repeated_bracket_notation(self, transport):
        recorder = transport((200, COST_PAGE))

        anthropic_enterprise.user_cost_report(
            "k", 1, date(2026, 6, 1), date(2026, 6, 3), group_by=("model", "product")
        )

        assert recorder.params.get_list("group_by[]") == ["model", "product"]
        assert recorder.params.get_list("products[]") == ["claude_code"]
        assert recorder.params["bucket_width"] == "1d"
        assert recorder.params["limit"] == "1000"

    def test_never_requests_before_the_data_floor(self, transport):
        recorder = transport((200, COST_PAGE))

        anthropic_enterprise.user_cost_report("k", 1, date(2025, 11, 1), date(2026, 1, 5))

        assert recorder.requests[0].url.params["starting_at"].startswith("2026-01-01")

    def test_a_window_entirely_before_the_floor_makes_no_request(self, transport):
        recorder = transport()

        rows = anthropic_enterprise.user_cost_report("k", 1, date(2025, 1, 1), date(2025, 6, 1))

        assert rows == []
        assert recorder.requests == []

    def test_splits_a_range_longer_than_31_days(self, transport):
        recorder = transport((200, COST_PAGE), (200, COST_PAGE))

        anthropic_enterprise.user_cost_report("k", 1, date(2026, 3, 1), date(2026, 4, 20))

        assert len(recorder.requests) == 2
        starts = [req.url.params["starting_at"][:10] for req in recorder.requests]
        assert starts == ["2026-03-01", "2026-04-01"]

    def test_date_windows_never_exceed_the_documented_maximum(self):
        windows = list(anthropic_enterprise.date_windows(date(2026, 1, 1), date(2026, 6, 30)))

        assert all((end - start).days + 1 <= 31 for start, end in windows)
        assert windows[0][0] == date(2026, 1, 1)
        assert windows[-1][1] == date(2026, 6, 30)


class TestEnterpriseParsing:
    def test_amount_is_a_decimal_string_in_cents(self, transport):
        """41280 cents is $412.80, which is 412_800_000 micros."""
        transport((200, COST_PAGE))

        [row] = anthropic_enterprise.user_cost_report("k", 1, date(2026, 6, 1), date(2026, 6, 1))

        assert row.cost_usd_micros == 412_800_000

    def test_large_amounts_keep_every_cent(self):
        # A float would lose precision here; Decimal must not.
        assert anthropic_enterprise.cents_to_micros("987654321.123456") == 9_876_543_211_235

    def test_carries_actor_model_and_day(self, transport):
        transport((200, COST_PAGE))

        [row] = anthropic_enterprise.user_cost_report("k", 1, date(2026, 6, 1), date(2026, 6, 1))

        assert row.actor_key == "dev@acme.example"
        assert row.actor_type == "user"
        assert row.model == "claude-opus-4-5-20251101"
        assert row.day == date(2026, 6, 1)

    def test_falls_back_to_the_user_id_when_there_is_no_email(self, transport):
        page = json.loads(json.dumps(COST_PAGE))
        page["data"][0]["actor"] = {"type": "user_actor", "user_id": "user_9", "email": None}
        transport((200, page))

        [row] = anthropic_enterprise.user_cost_report("k", 1, date(2026, 6, 1), date(2026, 6, 1))

        assert row.actor_key == "user_9"

    def test_records_the_refresh_watermark(self, transport):
        transport((200, COST_PAGE))

        [row] = anthropic_enterprise.user_cost_report("k", 1, date(2026, 6, 1), date(2026, 6, 1))

        assert row.data_refreshed_at is not None
        assert row.data_refreshed_at.isoformat() == "2026-06-15T08:00:00+00:00"

    def test_usage_keeps_the_two_cache_write_tiers_apart(self, transport):
        transport((200, USAGE_PAGE))

        [row] = anthropic_enterprise.user_usage_report("k", 1, date(2026, 6, 1), date(2026, 6, 1))

        assert row.input_tokens == 1_000_000
        assert row.output_tokens == 250_000
        assert row.cache_read_tokens == 500_000
        assert row.cache_creation_5m_tokens == 200_000
        assert row.cache_creation_1h_tokens == 100_000
        assert row.cache_creation_tokens == 300_000

    def test_flattens_bucketed_responses(self, transport):
        bucketed = {
            "data": [
                {
                    "starting_at": "2026-06-01T00:00:00Z",
                    "results": [{"amount": "100", "model": "m", "actor": {"user_id": "u"}}],
                }
            ],
            "has_more": False,
        }
        transport((200, bucketed))

        [row] = anthropic_enterprise.user_cost_report("k", 1, date(2026, 6, 1), date(2026, 6, 1))

        assert row.day == date(2026, 6, 1)
        assert row.cost_usd_micros == 1_000_000


class TestEnterprisePagination:
    def test_follows_next_page(self, transport):
        first = {**COST_PAGE, "has_more": True, "next_page": "cursor_2"}
        recorder = transport((200, first), (200, COST_PAGE))

        rows = anthropic_enterprise.user_cost_report("k", 1, date(2026, 6, 1), date(2026, 6, 1))

        assert len(rows) == 2
        assert recorder.all_params("page") == [[], ["cursor_2"]]

    def test_410_restarts_from_page_one(self, transport):
        """A refresh mid-pagination voids every page already read, not just the next."""
        first = {**COST_PAGE, "has_more": True, "next_page": "cursor_2"}
        recorder = transport(
            (200, first),
            (410, {"error": "cursor expired"}),
            (200, COST_PAGE),
        )

        rows = anthropic_enterprise.user_cost_report("k", 1, date(2026, 6, 1), date(2026, 6, 1))

        assert len(rows) == 1
        assert recorder.all_params("page") == [[], ["cursor_2"], []]

    def test_gives_up_after_repeated_cursor_expiry(self, transport):
        expiring = {**COST_PAGE, "has_more": True, "next_page": "cursor_2"}
        transport(*[(200, expiring), (410, {})] * 3)

        with pytest.raises(CursorExpired):
            anthropic_enterprise.user_cost_report("k", 1, date(2026, 6, 1), date(2026, 6, 1))

    def test_wrong_key_type_is_reported_as_an_auth_failure(self, transport):
        transport((403, {"error": "requires read:analytics"}))

        with pytest.raises(AuthFailed, match="read:analytics"):
            anthropic_enterprise.user_cost_report("k", 1, date(2026, 6, 1), date(2026, 6, 1))

    def test_non_enterprise_org_is_reported_as_not_entitled(self, transport):
        transport((404, {}))

        with pytest.raises(NotEntitled):
            anthropic_enterprise.user_cost_report("k", 1, date(2026, 6, 1), date(2026, 6, 1))


# ---------------------------------------------------------------------------
# Detection, tasks and reconciliation
# ---------------------------------------------------------------------------


@pytest.fixture
def connection(tenant_a):
    return AnthropicConnection.objects.create(
        tenant=tenant_a,
        admin_key_encrypted=encrypt("sk-ant-admin01-x"),
        analytics_key_encrypted=encrypt("sk-ant-analytics-x"),
    )


class TestDetect:
    def test_admin_wins_when_it_returns_data(self, transport, connection):
        transport((200, ADMIN_DAY))

        assert detect_connector(connection.tenant) == AnthropicConnection.Flavor.ADMIN
        connection.refresh_from_db()
        assert connection.detected_at is not None

    def test_falls_back_to_enterprise_when_admin_is_empty(self, transport, connection):
        """The subscription-org case: authenticates, reports nothing, ever."""
        transport(*([(200, {"data": [], "has_more": False})] * 3 + [(200, COST_PAGE)]))

        assert (
            detect_connector(connection.tenant, probe_days=3)
            == AnthropicConnection.Flavor.ENTERPRISE
        )

    def test_falls_back_to_enterprise_when_admin_rejects_the_key(self, transport, connection):
        transport((403, {}), (200, COST_PAGE))

        assert (
            detect_connector(connection.tenant, probe_days=1)
            == AnthropicConnection.Flavor.ENTERPRISE
        )

    def test_records_no_data_when_neither_works(self, transport, connection):
        transport((403, {}), (403, {}))

        assert (
            detect_connector(connection.tenant, probe_days=1) == AnthropicConnection.Flavor.NO_DATA
        )
        connection.refresh_from_db()
        assert connection.last_error


def test_the_beat_schedule_task_exists():
    """config.celery references this name; a typo would fail silently at 00:07."""
    from config.celery import app

    scheduled = {entry["task"] for entry in app.conf.beat_schedule.values()}
    assert "connectors.tasks.sync_all_tenants" in scheduled
    assert tasks.sync_all_tenants.name == "connectors.tasks.sync_all_tenants"


class TestSync:
    def test_admin_sync_stores_vendor_and_derived_cost(self, transport, connection):
        call_command("seed_prices", stdout=StringIO())
        today = date.today()
        page = json.loads(json.dumps(ADMIN_DAY))
        page["data"][0]["date"] = today.isoformat()
        transport(*[(200, page)] * (anthropic_admin.RESETTLE_DAYS + 1))

        tasks.sync_admin(connection)

        row = ConnectorActorDay.objects.get(
            source=Source.ADMIN_API, day=today, model="claude-opus-4-5-20251101"
        )
        assert row.cost_usd_vendor_micros == 1_860_000
        # Opus 4.5: 45230 in @$5, 12450 out @$25, 2340 write @$6.25, 8790 read @$0.50.
        expected = 226_150 + 311_250 + 14_625 + 4_395
        assert row.cost_usd_derived_micros == expected
        assert row.derived_is_partial is False
        assert row.delta_micros == row.cost_usd_derived_micros - 1_860_000

    def test_the_sync_records_which_plan_each_person_is_on(self, transport, connection):
        """The usage report is the only surface that says this, and nothing asked.

        `billing_mode` therefore stayed 'unknown' forever, which made every
        subscription/metered split in the rollups structurally zero and the
        seat-saving headline report no seats -- a wrong number derived from a
        field that no code populated.
        """
        from tenants.models import Developer, DeveloperIdentity

        # The plan is recorded against a person the identity spine has already
        # resolved -- record_plan deliberately declines to invent a Developer,
        # because resolution is about to create one and a second row would be
        # worse than a late plan.
        developer = Developer.objects.create(tenant_id=connection.tenant_id, display_name="Dev")
        DeveloperIdentity.objects.create(
            tenant_id=connection.tenant_id,
            developer=developer,
            kind=DeveloperIdentity.Kind.ANTHROPIC_EMAIL,
            value="dev@acme.example",
        )

        call_command("seed_prices", stdout=StringIO())
        page = json.loads(json.dumps(ADMIN_DAY))
        page["data"][0]["customer_type"] = "subscription"
        page["data"][0]["subscription_type"] = "max"
        page["data"][0]["actor"]["type"] = "user_actor"
        transport(*[(200, page)] * (anthropic_admin.RESETTLE_DAYS + 1))

        result = tasks.sync_admin(connection)

        assert result["plans"] > 0, "no plan observation was recorded"
        developer.refresh_from_db()
        assert developer.billing_mode == "subscription"
        assert developer.billing_plan == "max"

    def test_an_api_key_actor_is_not_given_a_seat(self, transport, connection):
        """An api_actor is a key, not a person, and holds no subscription."""
        call_command("seed_prices", stdout=StringIO())
        page = json.loads(json.dumps(ADMIN_DAY))
        page["data"][0]["actor"] = {"type": "api_actor", "api_key_name": "ci-deploy"}
        page["data"][0]["customer_type"] = "subscription"
        transport(*[(200, page)] * (anthropic_admin.RESETTLE_DAYS + 1))

        assert tasks.sync_admin(connection)["plans"] == 0

    def test_core_metrics_are_not_repeated_per_model(self, transport, connection):
        call_command("seed_prices", stdout=StringIO())
        transport(*[(200, ADMIN_DAY)] * (anthropic_admin.RESETTLE_DAYS + 1))

        tasks.sync_admin(connection)

        totals = ConnectorActorDay.objects.filter(source=Source.ADMIN_API)
        assert totals.get(model="").sessions == 4
        assert totals.get(model="claude-opus-4-5-20251101").sessions == 0

    def test_an_unpriced_model_is_flagged_not_silently_zeroed(self, transport, connection):
        page = json.loads(json.dumps(ADMIN_DAY))
        page["data"][0]["model_breakdown"][0]["model"] = "some-other-vendor-model"
        transport(*[(200, page)] * (anthropic_admin.RESETTLE_DAYS + 1))

        tasks.sync_admin(connection)

        row = ConnectorActorDay.objects.get(model="some-other-vendor-model")
        assert row.cost_usd_derived_micros == 0
        assert row.derived_is_partial is True
        assert lookup.unpriced_models("anthropic").filter(model="some-other-vendor-model").exists()

    def test_resync_updates_rather_than_duplicates(self, transport, connection):
        call_command("seed_prices", stdout=StringIO())
        pages = [(200, ADMIN_DAY)] * (anthropic_admin.RESETTLE_DAYS + 1) * 2
        transport(*pages)

        tasks.sync_admin(connection)
        tasks.sync_admin(connection)

        assert ConnectorActorDay.objects.filter(model="claude-opus-4-5-20251101").count() == 1

    def test_enterprise_sync_writes_both_sources(self, transport, connection):
        call_command("seed_prices", stdout=StringIO())
        recent = date.today() - timedelta(days=1)
        cost = json.loads(json.dumps(COST_PAGE))
        usage = json.loads(json.dumps(USAGE_PAGE))
        for page in (cost, usage):
            page["data"][0]["starting_at"] = f"{recent.isoformat()}T00:00:00Z"
        transport((200, cost), (200, usage))

        tasks.sync_enterprise(connection)

        authoritative = ConnectorActorDay.objects.get(source=Source.ENTERPRISE_COST)
        derived = ConnectorActorDay.objects.get(source=Source.ENTERPRISE_USAGE)
        assert authoritative.cost_usd_vendor_micros == 412_800_000
        assert authoritative.data_refreshed_at is not None
        # Opus 4.5: 1M in @$5, 250k out @$25, 500k read @$0.50, 200k 5m write
        # @$6.25, 100k 1h write @$10. The 1h tier is priced apart from the 5m one.
        assert derived.cost_usd_derived_micros == (
            5_000_000 + 6_250_000 + 250_000 + 1_250_000 + 1_000_000
        )
        assert derived.is_provisional is True

    def test_sync_tenant_records_an_error_instead_of_raising(self, transport, connection):
        connection.api_flavor = AnthropicConnection.Flavor.ADMIN
        connection.save(update_fields=["api_flavor"])
        transport(*[(403, {})])

        result = tasks.sync_tenant(connection.tenant_id)

        assert result["status"] == "error"
        connection.refresh_from_db()
        assert connection.last_error

    def test_sync_all_tenants_fans_out(self, transport, connection):
        transport(*[(200, ADMIN_DAY)] * 20)

        assert tasks.sync_all_tenants() == 1


def test_rate_limiter_paces_a_burst():
    """Real Redis, unique key: the bucket must actually make the caller wait."""
    import time
    import uuid

    from connectors.ratelimit import acquire

    key = f"test:bucket:{uuid.uuid4()}"
    acquire(key, rate_per_second=20, burst=1, timeout=5)
    started = time.monotonic()
    acquire(key, rate_per_second=20, burst=1, timeout=5)

    assert time.monotonic() - started > 0.01
