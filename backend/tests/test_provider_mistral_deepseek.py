"""Two vendors that see very little, pinned so nobody quietly makes them see more.

The fixtures are the vendors' own documented payloads -- Mistral's from the
`VibeWorkspaceStatsOUT` examples in its published OpenAPI document, DeepSeek's
from the example response on the `/user/balance` reference page. Inventing a
richer payload here would let an implementation that reads fields Mistral does
not send pass its own tests.

What these mostly assert is restraint: a workspace total must not become a
person, a wallet balance must not become spend, and a period a connector cannot
see must not come back as zero.
"""

from __future__ import annotations

from datetime import date

import pytest

from connectors.base import (
    BillingMode,
    Capability,
    ProviderError,
    SubjectKind,
    Window,
)
from connectors.providers.deepseek import DeepSeekProvider, balance_detail, to_micros
from connectors.providers.mistral import MistralProvider, _records, _unix

# --------------------------------------------------------------------------
# Mistral
# --------------------------------------------------------------------------

DECEMBER = Window(date(2025, 12, 1), date(2025, 12, 31))

# GET /v1/admin/analytics/vibe/code/usage/by_workspace, field-for-field as the
# spec documents it -- including the blocks this connector does not read.
VIBE_CODE = {
    "start_time": 1764547200,
    "end_time": 1767225600,
    "sessions": [
        {
            "day": "2025-12-17",
            "nb_sessions": 342,
            "nb_sessions_cli": 210,
            "nb_sessions_acp": 98,
            "nb_sessions_programmatic": 34,
        }
    ],
    "user_prompts": [
        {
            "day": "2025-12-17",
            "nb_prompts_total": 2450,
            "nb_prompts_cli": 1500,
            "nb_prompts_acp": 720,
            "nb_prompts_programmatic": 230,
        }
    ],
    "active_users": [
        {
            "day": "2025-12-17",
            "nb_active_users_total": 148,
            "nb_active_users_cli": 96,
            "nb_active_users_acp": 40,
            "nb_active_users_programmatic": 12,
        }
    ],
    "consumed_tokens": [
        {
            "day": "2025-12-17",
            "model": "codestral-latest",
            "cached_tokens": 128000,
            "input_tokens": 512000,
            "output_tokens": 98000,
        }
    ],
    "tool_calls": [
        {
            "day": "2025-12-17",
            "total": 890,
            "status_success": 780,
            "status_failure": 62,
            "status_skipped": 48,
            "approval_ask": 120,
            "approval_always": 700,
            "approval_never": 70,
        }
    ],
    "tool_calls_by_name": [{"day": "2025-12-17", "tool_name": "run_command", "count": 342}],
    "session_durations": [{"day": "2025-12-17", "total_duration_hours": 214.5}],
}


def test_consumed_tokens_become_one_record_per_model_per_day():
    record = next(_records(VIBE_CODE, DECEMBER, None))
    assert record.day == date(2025, 12, 17)
    assert record.model == "codestral-latest"
    assert record.tokens.input == 512000
    assert record.tokens.output == 98000


def test_the_single_cache_number_is_not_split_into_two():
    """Mistral reports one cache figure; read and creation are priced apart."""
    record = next(_records(VIBE_CODE, DECEMBER, None))
    assert record.tokens.cache_read == 128000
    assert record.tokens.cache_creation == 0


def test_a_workspace_total_is_never_filed_as_a_person():
    """PERSON would invent a developer and put a fictional head in a per-head figure."""
    record = next(_records(VIBE_CODE, DECEMBER, None))
    assert record.subject.kind is SubjectKind.AGGREGATE
    assert record.subject.external_id == "__unallocated__"


def test_an_org_wide_pull_stays_distinguishable_from_one_workspace():
    everything = next(_records(VIBE_CODE, DECEMBER, None))
    scoped = next(_records(VIBE_CODE, DECEMBER, "e2f0a7c4-1b6d-4a9e-8c3f-5d7b9a1c2e3f"))
    assert everything.dimensions["workspace_id"] == "__all__"
    assert scoped.dimensions["workspace_id"] == "e2f0a7c4-1b6d-4a9e-8c3f-5d7b9a1c2e3f"


def test_billing_mode_is_unknown_rather_than_guessed():
    """Nothing in the response says metered or seat-covered, so neither is claimed."""
    assert next(_records(VIBE_CODE, DECEMBER, None)).billing_mode is BillingMode.UNKNOWN


def test_no_vendor_cost_is_manufactured():
    """The endpoint reports tokens only; a zero here would read as a real zero."""
    assert next(_records(VIBE_CODE, DECEMBER, None)).cost_vendor_micros is None


def test_tool_call_stats_do_not_leak_into_usage_rows():
    """They are a daily org-wide tally with no model on them; there is no row to attach."""
    records = list(_records(VIBE_CODE, DECEMBER, None))
    assert len(records) == 1


def test_a_day_outside_the_chunk_is_dropped():
    """The upper bound sent is the following midnight, and inclusivity is undocumented.

    Without this, a boundary day returned by two adjacent chunks is counted twice.
    """
    november = Window(date(2025, 11, 1), date(2025, 11, 30))
    assert list(_records(VIBE_CODE, november, None)) == []


def test_a_malformed_day_is_dropped_rather_than_dated_to_the_chunk():
    """Dating an unparseable row to the window start would move real spend."""
    body = VIBE_CODE | {"consumed_tokens": [{"day": None, "model": "codestral-latest"}]}
    assert list(_records(body, DECEMBER, None)) == []


def test_window_bounds_are_midnight_utc():
    """A local midnight would shift a day's tokens into the neighbouring day."""
    # The two values Mistral uses in its own examples for December 2025.
    assert _unix(date(2025, 12, 1)) == 1764547200
    assert _unix(date(2026, 1, 1)) == 1767225600


def test_mistral_claims_only_the_model_breakdown_it_actually_has():
    provider = MistralProvider(admin_key="admin-key")
    assert provider.supports(Capability.PER_MODEL)
    # No subject on the response at all, so neither of these can be honest.
    assert not provider.supports(Capability.PER_SUBJECT_USAGE)
    assert not provider.supports(Capability.PER_SUBJECT_COST)
    # Reported, but only as a daily aggregate with no usage row to attach to.
    assert not provider.supports(Capability.TOOL_OUTCOMES)
    assert not provider.supports(Capability.BILLING_MODE)


def test_a_long_backfill_is_chunked_rather_than_asked_for_in_one_response():
    provider = MistralProvider(admin_key="admin-key")
    chunks = list(provider.windows(Window(date(2025, 12, 1), date(2026, 2, 15))))
    assert [c.start for c in chunks] == [
        date(2025, 12, 1),
        date(2026, 1, 1),
        date(2026, 2, 1),
    ]
    assert chunks[-1].end == date(2026, 2, 15)


# --------------------------------------------------------------------------
# DeepSeek
# --------------------------------------------------------------------------

# GET /user/balance, the example response from DeepSeek's API reference.
BALANCE = {
    "is_available": True,
    "balance_infos": [
        {
            "currency": "CNY",
            "total_balance": "110.00",
            "granted_balance": "10.00",
            "topped_up_balance": "100.00",
        }
    ],
}


def test_the_balance_probe_reports_every_figure_in_micros():
    detail = balance_detail(BALANCE)
    assert detail["is_available"] == "true"
    assert detail["CNY.total_balance_micros"] == "110000000"
    assert detail["CNY.granted_balance_micros"] == "10000000"
    assert detail["CNY.topped_up_balance_micros"] == "100000000"


def test_currency_is_part_of_every_key():
    """CNY and USD are both documented; a bare total would invite summing them."""
    both = {
        "is_available": True,
        "balance_infos": [
            BALANCE["balance_infos"][0],
            {
                "currency": "USD",
                "total_balance": "15.50",
                "granted_balance": "0.00",
                "topped_up_balance": "15.50",
            },
        ],
    }
    detail = balance_detail(both)
    assert detail["CNY.total_balance_micros"] == "110000000"
    assert detail["USD.total_balance_micros"] == "15500000"


def test_money_survives_the_conversion_exactly():
    """Via Decimal: 0.1 + 0.2 arithmetic on a balance is a visible drift on a page."""
    assert to_micros("0.07") == 70_000
    assert to_micros("9007199254740.99") == 9_007_199_254_740_990_000
    assert to_micros(None) is None
    assert to_micros("not a number") is None


def test_fetch_refuses_loudly_instead_of_reporting_a_month_of_zero():
    """An empty iterable here would be invisible data loss for a whole period."""
    provider = DeepSeekProvider(api_key="sk-x")
    with pytest.raises(ProviderError) as caught:
        provider.fetch(Window(date(2026, 1, 1), date(2026, 1, 31)))
    assert "no usage or billing API" in str(caught.value)


def test_the_refusal_happens_on_the_call_not_on_iteration():
    """A generator body would look like a clean empty result until someone iterated it."""
    provider = DeepSeekProvider(api_key="sk-x")
    try:
        provider.fetch(Window(date(2026, 1, 1), date(2026, 1, 31)))
    except ProviderError:
        return
    pytest.fail("fetch() returned instead of raising, so the failure is deferred")


def test_deepseek_declares_no_capabilities_at_all():
    """Empty on purpose: the vendor reports no usage, so there is nothing to offer."""
    provider = DeepSeekProvider(api_key="sk-x")
    assert provider.capabilities == frozenset()
    for capability in Capability:
        assert not provider.supports(capability)
