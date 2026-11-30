"""GET .../analytics/model-compare's query layer, against a real ClickHouse.

`queries.model_compare` reads three different shapes of data -- a day-grain
rollup (`agg_developer_daily`) for cost and tokens, migration 0022's two
session-scoped aggregates joined at tenant-window grain for real tool-call
outcomes, and a Postgres table for line-edit ranges -- so this is exactly the
kind of query mocking would give false confidence about: `AggregateFunction`
state merges, the `has(kept_models, ...)` fold, and the join between
`agg_session_step` and `agg_session_tool_call`.

Uses `tenant_a` (a real Postgres `Tenant`, numeric pk) rather than the
synthetic hex ids `test_analytics_clickhouse.py`'s own `tenant` fixture
produces, because the edited-lines test needs `SessionLineEdit` rows that join
against a real tenant id.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

import clickhouse_connect
import pytest

from analytics import guard, queries
from analytics.queries import Window
from analytics.tasks import rebuild
from ingest.models import Session as IngestSession
from ingest.models import SessionLineEdit
from tests import test_analytics_clickhouse as harness

pytestmark = [pytest.mark.clickhouse, pytest.mark.django_db]

EVENT_COLUMNS = [*harness.EVENT_COLUMNS, "tool"]

# Anchored to today, like test_session_panels_clickhouse.py: event_raw carries
# a 90-day TTL and the harness's fixed T0 is long past it.
T0 = datetime.combine(date.today(), time(9, 0))
DAY = T0.date()

ch_conn = harness.ch_conn
ch_server = harness.ch_server
ch = harness.ch


@pytest.fixture(autouse=True)
def guarded(ch, ch_conn, monkeypatch):
    """Point TenantQuery's one read client at the throwaway database.

    Every query `model_compare` runs goes through `analytics.guard.TenantQuery`,
    which builds its client from Django settings by default -- the production
    database, not this test's disposable one.
    """
    client = clickhouse_connect.get_client(**ch_conn, database=ch.database)
    monkeypatch.setattr(guard, "_client", client)
    return client


def event(
    ch, tenant, session, ts, *, tool="claude_code", event_name="api_request", **kwargs
) -> list:
    row = ch.event(tenant, session, ts, event_name=f"{tool}.{event_name}", **kwargs)
    return [*row, tool]


def api_request(ch, tenant, session, ts, *, model, cost, input_tokens, output_tokens, cache_read):
    return event(
        ch,
        tenant,
        session,
        ts,
        model=model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost=cost,
        attributes={"cache_read_tokens": str(cache_read), "cache_creation_tokens": "0"},
    )


def tool_result(ch, tenant, session, ts, *, call_id, success):
    return event(
        ch,
        tenant,
        session,
        ts,
        event_name="tool_result",
        attributes={
            "tool_name": "Bash",
            "call_id": call_id,
            "success": "true" if success else "false",
        },
    )


@pytest.fixture
def two_models(ch, tenant_a):
    """Model A: one session, 25 requests, a third of its input from cache, two
    tool-call failures out of ten. Model B: two sessions, 30 requests total, no
    cache reads at all, every tool call succeeds. Model C: five requests --
    below the default floor of 20, so it must fold into `__other__`.
    """
    tenant = str(tenant_a.pk)
    rows: list[list] = []

    for i in range(25):
        rows.append(
            api_request(
                ch,
                tenant,
                "s-a",
                T0 + timedelta(seconds=i),
                model="claude-sonnet-4-5",
                cost=1000,
                input_tokens=100,
                output_tokens=50,
                cache_read=50,
            )
        )
    for i in range(10):
        rows.append(
            tool_result(
                ch, tenant, "s-a", T0 + timedelta(seconds=i), call_id=f"a-{i}", success=i < 8
            )
        )

    for session in ("s-b1", "s-b2"):
        for i in range(15):
            rows.append(
                api_request(
                    ch,
                    tenant,
                    session,
                    T0 + timedelta(seconds=i),
                    model="claude-opus-4-1",
                    cost=2000,
                    input_tokens=200,
                    output_tokens=100,
                    cache_read=0,
                )
            )
        for i in range(4):
            rows.append(
                tool_result(
                    ch,
                    tenant,
                    session,
                    T0 + timedelta(seconds=i),
                    call_id=f"{session}-{i}",
                    success=True,
                )
            )

    for i in range(5):
        rows.append(
            api_request(
                ch,
                tenant,
                "s-c",
                T0 + timedelta(seconds=i),
                model="claude-haiku-3-5",
                cost=100,
                input_tokens=10,
                output_tokens=5,
                cache_read=0,
            )
        )

    ch.insert("event_raw", rows, EVENT_COLUMNS)
    rebuild(ch.client, tenant, DAY, DAY, database=ch.database)

    for session_id in ("s-a", "s-b1", "s-b2", "s-c"):
        IngestSession.objects.create(
            tenant=tenant_a, session_id=session_id, started_at=T0, last_seen_at=T0
        )

    return tenant


def _row(results: list[dict], model: str) -> dict:
    return next(r for r in results if r["model"] == model)


def test_two_models_get_correct_rates_and_ratios(ch, two_models):
    window = Window(tenant_id=two_models, start=DAY, end=DAY)

    result = queries.model_compare(window)

    a = _row(result["results"], "claude-sonnet-4-5")
    assert a["requests"]["value"] == 25
    assert a["sessions"]["value"] == 1
    assert a["cost"]["value"] == 25_000
    assert a["cost"]["estimated"] is True
    assert a["cost_per_session"]["value"] == 25_000
    assert a["input_tokens"]["value"] == 25 * 100
    assert a["output_tokens"]["value"] == 25 * 50
    # cache_read / (cache_read + input) = (25*50) / (25*50 + 25*100) = 1/3
    assert a["cache_hit_rate"]["value"] == pytest.approx(1 / 3, abs=1e-4)
    assert a["cache_hit_rate"]["unit"] == "ratio"
    assert a["tool_calls_per_session"]["value"] == 10
    assert a["tool_failure_rate"]["value"] == pytest.approx(0.2)
    assert a["avg_output_per_request"]["value"] == 50

    b = _row(result["results"], "claude-opus-4-1")
    assert b["requests"]["value"] == 30
    assert b["sessions"]["value"] == 2
    assert b["cost"]["value"] == 60_000
    assert b["cost_per_session"]["value"] == 30_000
    assert b["cache_hit_rate"]["value"] == 0.0
    assert b["tool_calls_per_session"]["value"] == 4
    assert b["tool_failure_rate"]["value"] == 0.0

    assert result["min_requests"] == queries.MODEL_COMPARE_FLOOR


def test_below_floor_model_folds_into_other(ch, two_models):
    window = Window(tenant_id=two_models, start=DAY, end=DAY)

    result = queries.model_compare(window)

    models = {r["model"] for r in result["results"]}
    assert "claude-haiku-3-5" not in models
    assert queries.OTHER in models
    assert result["folded_models"] == 1

    other = _row(result["results"], queries.OTHER)
    assert other["requests"]["value"] == 5
    assert other["sessions"]["value"] == 1
    assert other["cost"]["value"] == 500


def test_edited_lines_join_against_postgres_and_dedupe_overlapping_ranges(ch, tenant_a, two_models):
    """Two overlapping edits to the same file in the same session must not be
    double-counted, mirroring `ingest.views`'s own line-attribution endpoint.
    Model B has no line-edit rows at all, so it must report `None`, not zero.
    """
    session = IngestSession.objects.get(tenant=tenant_a, session_id="s-a")
    SessionLineEdit.objects.create(
        tenant=tenant_a,
        session=session,
        repo_key="github.com/acme/app",
        path="app.py",
        ranges=[[1, 10]],
        observed_at=T0,
    )
    SessionLineEdit.objects.create(
        tenant=tenant_a,
        session=session,
        repo_key="github.com/acme/app",
        path="app.py",
        ranges=[[5, 15]],
        observed_at=T0,
    )

    window = Window(tenant_id=two_models, start=DAY, end=DAY)
    result = queries.model_compare(window)

    a = _row(result["results"], "claude-sonnet-4-5")
    assert a["edited_lines"]["value"] == 15, "ranges [1,10] and [5,15] union to 1..15"
    assert a["cost_per_edited_line"]["value"] == round(25_000 / 15)

    b = _row(result["results"], "claude-opus-4-1")
    assert b["edited_lines"]["value"] is None
    assert b["edited_lines"]["suppressed"] is False, "unmeasured, not privacy-suppressed"
    assert b["cost_per_edited_line"]["value"] is None


def test_empty_window_returns_empty_list_not_an_error(ch, tenant_a):
    window = Window(tenant_id=str(tenant_a.pk), start=DAY, end=DAY)

    result = queries.model_compare(window)

    assert result == {
        "results": [],
        "min_requests": queries.MODEL_COMPARE_FLOOR,
        "folded_models": 0,
    }


def test_a_foreign_tenants_data_is_invisible(ch, two_models, tenant_a):
    other_tenant = str(int(tenant_a.pk) + 1_000_000)
    window = Window(tenant_id=other_tenant, start=DAY, end=DAY)

    assert queries.model_compare(window) == {
        "results": [],
        "min_requests": queries.MODEL_COMPARE_FLOOR,
        "folded_models": 0,
    }
