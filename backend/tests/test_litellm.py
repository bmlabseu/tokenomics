"""The LiteLLM connector, against a mock transport. No network anywhere here."""

from __future__ import annotations

import functools
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from cryptography.fernet import Fernet
from django.core.cache import cache
from django.utils import timezone

from connectors import litellm
from connectors.litellm import AgentSpendRow, LiteLLMConnection, OwnershipConfidence
from connectors.retry import AuthFailed, NotEntitled
from pricing import lookup
from pricing.models import ModelPrice, TokenType

FERNET_KEY = Fernet.generate_key().decode()

pytestmark = pytest.mark.django_db

BASE_URL = "https://litellm.acme.internal"
MASTER_KEY = "sk-master-1234"


@pytest.fixture(autouse=True)
def _no_pacing(monkeypatch, settings):
    settings.CRYPTOGRAPHY_KEYS = [FERNET_KEY]
    monkeypatch.setattr(litellm, "acquire", lambda *a, **k: None)
    monkeypatch.setattr("connectors.retry._sleep", lambda *a, **k: None)
    cache.clear()
    lookup.invalidate()
    yield
    cache.clear()


class Recorder:
    """Captures every request and replays a scripted list of responses."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status, body = self.responses.pop(0) if self.responses else (200, _page([]))
        return httpx.Response(status, json=body, request=request)

    @property
    def params(self) -> httpx.QueryParams:
        return self.requests[-1].url.params


@pytest.fixture
def transport(monkeypatch):
    def _install(*responses) -> Recorder:
        recorder = Recorder(responses)
        monkeypatch.setattr(
            httpx,
            "Client",
            functools.partial(httpx.Client, transport=httpx.MockTransport(recorder), timeout=5.0),
        )
        return recorder

    return _install


def _page(rows: list[dict]) -> dict:
    return {
        "data": rows,
        "total": len(rows),
        "page": 1,
        "page_size": litellm.PAGE_SIZE,
        "total_pages": 1,
    }


def _row(**overrides) -> dict:
    row = {
        "request_id": "chatcmpl-abc123",
        "call_type": "acompletion",
        "api_key": "hashed-vk-1",
        "spend": 0.0123456,
        "total_tokens": 1500,
        "prompt_tokens": 1000,
        "completion_tokens": 500,
        "startTime": "2026-06-01T10:00:00",
        "endTime": "2026-06-01T10:00:04",
        "model": "gpt-4.1",
        "model_group": "gpt-4.1",
        "custom_llm_provider": "openai",
        "api_base": "https://api.openai.com",
        "user": "svc-invoices",
        "metadata": {"spend_logs_metadata": {"service": "invoice-extractor", "env": "prod"}},
        "cache_hit": False,
        "request_tags": ["team:payments"],
        "team_id": "team_payments",
        "organization_id": "org_acme",
        "end_user": "customer-77",
        "session_id": "sess-1",
        "status": "success",
        "agent_id": "invoice-extractor",
    }
    row.update(overrides)
    return row


@pytest.fixture
def priced(db):
    for token_type, rate in ((TokenType.INPUT, 2_000_000), (TokenType.OUTPUT, 8_000_000)):
        ModelPrice.objects.create(
            provider="openai",
            model="gpt-4.1",
            token_type=token_type,
            usd_micros_per_million_tokens=rate,
            valid_from="2026-01-01",
            source="test",
        )
    lookup.invalidate()


@pytest.fixture
def connection(tenant_a):
    connection = LiteLLMConnection(tenant=tenant_a, base_url=BASE_URL)
    connection.set_master_key(MASTER_KEY)
    connection.save()
    return connection


# ---------------------------------------------------------------------------
# Reading the gateway
# ---------------------------------------------------------------------------


def test_calls_the_documented_endpoint_with_the_master_key(transport):
    recorder = transport((200, _page([_row()])))
    start = datetime(2026, 6, 1, tzinfo=UTC)

    list(litellm.fetch_spend_logs(BASE_URL, MASTER_KEY, start, start + timedelta(hours=1)))

    request = recorder.requests[0]
    assert request.url.path == "/spend/logs/v2"
    assert request.headers["Authorization"] == f"Bearer {MASTER_KEY}"
    assert recorder.params["start_date"] == "2026-06-01 00:00:00"
    assert recorder.params["end_date"] == "2026-06-01 01:00:00"
    assert recorder.params["sort_by"] == "startTime"
    assert recorder.params["sort_order"] == "asc"


def test_pages_until_a_short_page(transport, monkeypatch):
    monkeypatch.setattr(litellm, "PAGE_SIZE", 2)
    full = [_row(request_id="a"), _row(request_id="b")]
    recorder = transport(
        (200, {"data": full}),
        (200, {"data": [_row(request_id="c")]}),
    )

    logs = list(
        litellm.fetch_spend_logs(
            BASE_URL, MASTER_KEY, datetime(2026, 6, 1, tzinfo=UTC), timezone.now(), page_size=2
        )
    )

    assert [log.request_id for log in logs] == ["a", "b", "c"]
    assert [request.url.params["page"] for request in recorder.requests] == ["1", "2"]


def test_a_rejected_key_raises(transport):
    transport((401, {"detail": "no"}))
    with pytest.raises(AuthFailed):
        list(litellm.fetch_spend_logs(BASE_URL, MASTER_KEY, timezone.now(), timezone.now()))


def test_a_proxy_without_the_route_raises(transport):
    transport((404, {"detail": "not found"}))
    with pytest.raises(NotEntitled):
        list(litellm.fetch_spend_logs(BASE_URL, MASTER_KEY, timezone.now(), timezone.now()))


# ---------------------------------------------------------------------------
# The agent subject
# ---------------------------------------------------------------------------


def test_rows_are_agent_subjects_with_no_repo_or_pr(tenant_a, priced):
    """`repo_key`/`pr_number` exist on the model (declared linkage --
    clickhouse/migrations/0027_agent_repo_linkage.sql) but default to
    undeclared for a row whose request carried no `tokenomics.repo_key`/
    `tokenomics.pr_number` tag, which `_row()` does not."""
    litellm.store(tenant_a.pk, litellm.parse(_row()))
    stored = AgentSpendRow.objects.get()

    assert stored.subject_type == "agent"
    assert stored.subject_id == "invoice-extractor"
    assert stored.identity_coverage is True
    assert stored.ownership_confidence == OwnershipConfidence.EXACT
    assert stored.repo_key == ""
    assert stored.pr_number == 0

    columns = {field.name for field in AgentSpendRow._meta.get_fields()}
    assert not columns & {
        "repo",
        "branch",
        "pull_request",
        "head_sha",
        "developer",
        "developer_id",
    }


def test_service_environment_and_customer_come_across(tenant_a, priced):
    litellm.store(tenant_a.pk, litellm.parse(_row()))
    stored = AgentSpendRow.objects.get()

    assert stored.service == "invoice-extractor"
    assert stored.environment == "prod"
    assert stored.customer == "customer-77"
    assert stored.team_external_id == "team_payments"
    assert stored.organization_external_id == "org_acme"
    assert stored.virtual_key == "hashed-vk-1"


def test_dimensions_fall_back_to_request_tags(tenant_a, priced):
    log = litellm.parse(
        _row(metadata={}, request_tags=["service:reconciler", "environment:staging"])
    )
    assert litellm.dimensions(log)["service"] == "reconciler"
    assert litellm.dimensions(log)["environment"] == "staging"


def test_a_team_falls_back_to_being_the_subject(tenant_a, priced):
    litellm.store(tenant_a.pk, litellm.parse(_row(agent_id="")))
    stored = AgentSpendRow.objects.get()

    assert stored.subject_id == "team_payments"
    assert stored.identity_coverage is True


def test_uninstrumented_spend_is_a_row_not_a_null(tenant_a, priced):
    litellm.store(tenant_a.pk, litellm.parse(_row(agent_id="", team_id="")))
    stored = AgentSpendRow.objects.get()

    assert stored.subject_id == "__unallocated__"
    assert stored.identity_coverage is False
    assert stored.ownership_confidence == OwnershipConfidence.UNKNOWN


# ---------------------------------------------------------------------------
# Cost
# ---------------------------------------------------------------------------


def test_cost_is_derived_and_the_vendor_figure_only_reconciles(tenant_a, priced):
    litellm.store(tenant_a.pk, litellm.parse(_row()))
    stored = AgentSpendRow.objects.get()

    # 1000 input at $2/MTok + 500 output at $8/MTok = $0.006
    assert stored.cost_usd_derived_micros == 6_000
    assert stored.cost_usd_vendor_micros == 12_346
    assert stored.derived_is_partial is False
    assert stored.delta_micros == 6_000 - 12_346


def test_an_unpriced_model_is_partial_not_free(tenant_a, priced):
    litellm.store(tenant_a.pk, litellm.parse(_row(model="some-new-model")))
    stored = AgentSpendRow.objects.get()

    assert stored.cost_usd_derived_micros == 0
    assert stored.derived_is_partial is True
    assert lookup.unpriced_models().filter(model="some-new-model").exists()


def test_the_vendor_float_never_becomes_a_python_float():
    # 0.07 * 1_000_000 through a float is 69999.99999999999.
    assert litellm.spend_to_micros(0.07) == 70_000
    assert litellm.spend_to_micros("0.0000005") == 1
    assert litellm.spend_to_micros(None) is None
    assert litellm.spend_to_micros("not a number") is None


# ---------------------------------------------------------------------------
# Idempotency and incremental polling
# ---------------------------------------------------------------------------


def test_overlapping_windows_do_not_duplicate(transport, connection, priced):
    rows = [_row(request_id="r1"), _row(request_id="r2")]
    transport((200, _page(rows)), (200, _page([])))
    first = litellm.poll(connection, now=datetime(2026, 6, 1, 12, tzinfo=UTC))

    # The same rows come back inside the overlap window on the next poll.
    transport((200, _page(rows)), (200, _page([])))
    second = litellm.poll(connection, now=datetime(2026, 6, 1, 12, 5, tzinfo=UTC))

    assert first["written"] == 2
    assert second["seen"] == 2
    assert second["written"] == 0
    assert AgentSpendRow.objects.count() == 2


def test_a_revised_row_updates_in_place(transport, connection, priced):
    transport((200, _page([_row(spend=0.01)])), (200, _page([])))
    litellm.poll(connection, now=datetime(2026, 6, 1, 12, tzinfo=UTC))

    transport((200, _page([_row(spend=0.02, completion_tokens=900)])), (200, _page([])))
    litellm.poll(connection, now=datetime(2026, 6, 1, 12, 5, tzinfo=UTC))

    stored = AgentSpendRow.objects.get()
    assert AgentSpendRow.objects.count() == 1
    assert stored.cost_usd_vendor_micros == 20_000
    assert stored.completion_tokens == 900
    # Derived cost is recomputed from tokens, not taken from their revision.
    assert stored.cost_usd_derived_micros == 2_000 + 7_200


def test_the_first_poll_backfills_and_later_ones_overlap(transport, connection):
    recorder = transport((200, _page([])))
    now = datetime(2026, 6, 10, 12, tzinfo=UTC)
    litellm.poll(connection, now=now)

    assert recorder.params["start_date"] == "2026-06-03 12:00:00"
    connection.refresh_from_db()
    assert connection.polled_through == now

    recorder = transport((200, _page([])))
    litellm.poll(connection, now=now + timedelta(hours=1))
    assert recorder.params["start_date"] == "2026-06-10 11:45:00"


def test_two_tenants_never_collide_on_a_request_id(transport, tenant_a, tenant_b, priced):
    litellm.store(tenant_a.pk, litellm.parse(_row()))
    litellm.store(tenant_b.pk, litellm.parse(_row()))

    assert AgentSpendRow.objects.filter(tenant=tenant_a).count() == 1
    assert AgentSpendRow.objects.filter(tenant=tenant_b).count() == 1


def test_a_row_without_a_request_id_is_skipped(transport, connection, priced):
    transport((200, _page([_row(request_id=None), _row(request_id="ok")])), (200, _page([])))
    result = litellm.poll(connection, now=datetime(2026, 6, 1, 12, tzinfo=UTC))

    assert result["written"] == 1
    assert AgentSpendRow.objects.get().request_id == "ok"


def test_a_failing_poll_is_recorded_not_raised(transport, connection):
    transport((401, {"detail": "no"}))
    result = litellm.poll_tenant(connection.tenant_id)

    connection.refresh_from_db()
    assert result["status"] == "error"
    assert "rejected" in connection.last_error
    assert connection.polled_through is None


def test_the_master_key_is_encrypted_at_rest(connection):
    assert connection.master_key == MASTER_KEY
    assert MASTER_KEY.encode() not in bytes(connection.master_key_encrypted)


def test_a_disconnected_tenant_is_a_no_op(tenant_a):
    assert litellm.poll_tenant(tenant_a.pk)["status"] == "not_connected"
