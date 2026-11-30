"""The provider contract, and the one implementation that proves it.

The point of the base classes is that a new vendor is a parsing exercise. These
tests pin the parts that are easy to get subtly wrong: a machine actor filed as
a person invents a developer, and a subscription seat counted as metered spend
double-counts the invoice.
"""

from __future__ import annotations

from datetime import date

import pytest

from connectors import base
from connectors.base import BillingMode, Capability, SubjectKind, UsageProvider, Window
from connectors.providers.anthropic_claude_code import AnthropicClaudeCodeProvider, _records

DAY = date(2026, 8, 17)

ROW = {
    "actor": {"type": "user_actor", "email_address": "Victor@Acme.Example"},
    "customer_type": "subscription",
    "subscription_type": "team",
    "is_remote": False,
    "terminal_type": "iTerm.app",
    "organization_id": "org-1",
    "core_metrics": {"num_sessions": 15},
    "model_breakdown": [
        {
            "model": "claude-opus-4-5",
            "tokens": {"input": 45230, "output": 12450, "cache_read": 8790, "cache_creation": 2340},
            "estimated_cost": {"amount": 186, "currency": "USD"},
        }
    ],
}


def test_a_person_actor_becomes_a_person_subject():
    record = next(_records(DAY, ROW))
    assert record.subject.kind is SubjectKind.PERSON
    # Lowercased: the identity spine matches case-insensitively, and two casings
    # of one address would otherwise be two developers.
    assert record.subject.external_id == "victor@acme.example"


def test_an_api_key_actor_is_never_a_person():
    row = ROW | {"actor": {"type": "api_actor", "api_key_name": "ci-deploy"}}
    record = next(_records(DAY, row))
    assert record.subject.kind is SubjectKind.MACHINE
    assert record.subject.external_id == "ci-deploy"


def test_a_subscription_seat_is_not_metered_spend():
    """The tokens are real; the money is not. Counted, but labelled."""
    record = next(_records(DAY, ROW))
    assert record.billing_mode is BillingMode.SUBSCRIPTION
    assert record.dimensions["subscription_type"] == "team"
    assert record.tokens.input == 45230


def test_an_api_customer_is_metered():
    row = ROW | {"customer_type": "api", "subscription_type": None}
    assert next(_records(DAY, row)).billing_mode is BillingMode.METERED


def test_vendor_cost_is_carried_in_micros_and_marked_as_the_vendors():
    record = next(_records(DAY, ROW))
    # 186 cents -> 1_860_000 micros.
    assert record.cost_vendor_micros == 1_860_000


def test_remote_sessions_stay_distinguishable():
    """Claude Code on the web is reported as its own row; keep that."""
    local = next(_records(DAY, ROW))
    remote = next(_records(DAY, ROW | {"is_remote": True}))
    assert local.dimensions["is_remote"] == "false"
    assert remote.dimensions["is_remote"] == "true"


def test_the_provider_does_not_claim_per_subject_cost():
    """The vendor's cost report cannot group by account, so we must not imply it."""
    provider = AnthropicClaudeCodeProvider(admin_key="sk-ant-admin-x")
    assert provider.supports(Capability.PER_SUBJECT_USAGE)
    assert provider.supports(Capability.BILLING_MODE)
    assert not provider.supports(Capability.PER_SUBJECT_COST)


def test_windows_are_chunked_to_what_the_endpoint_accepts():
    """One day per call: a range request would silently return one day of data."""
    provider = AnthropicClaudeCodeProvider(admin_key="k")
    chunks = list(provider.windows(Window(date(2026, 8, 1), date(2026, 8, 4))))
    assert [c.start for c in chunks] == [
        date(2026, 8, 1),
        date(2026, 8, 2),
        date(2026, 8, 3),
        date(2026, 8, 4),
    ]
    assert all(c.start == c.end for c in chunks)


def test_the_provider_is_discoverable_through_the_registry():
    import connectors.providers  # noqa: F401  -- import registers

    assert base.get("anthropic_claude_code") is AnthropicClaudeCodeProvider
    assert AnthropicClaudeCodeProvider in base.available(UsageProvider)


def test_a_backwards_window_is_rejected():
    with pytest.raises(ValueError):
        Window(date(2026, 8, 4), date(2026, 8, 1))


def test_a_subject_cannot_be_anonymous_by_accident():
    """An empty id would group every unknown actor into one fictional person."""
    with pytest.raises(ValueError):
        base.SubjectRef(kind=SubjectKind.PERSON, external_id="", namespace="anthropic")


def test_a_record_can_carry_a_non_token_meter():
    """Managed agent platforms bill compute, not tokens.

    Agent Engine meters vCPU-seconds and GiB-seconds and publishes them
    per-agent and exactly. With nowhere to put them the only precise meter those
    platforms expose would be unrepresentable, and their cost could never be
    derived from our own price table.
    """
    record = base.UsageRecord(
        day=date(2026, 8, 17),
        subject=base.SubjectRef(
            kind=SubjectKind.AGENT, external_id="invoice-triage", namespace="google"
        ),
        model="",
        tokens=base.TokenCounts(),
        quantities={"vcpu_seconds": 1_500_000, "gib_seconds": 512_000_000},
    )

    assert record.quantities["vcpu_seconds"] == 1_500_000
    assert record.tokens.total == 0, "a compute-metered agent has no tokens to report"


def test_a_meter_cannot_run_backwards():
    with pytest.raises(ValueError):
        base.UsageRecord(
            day=date(2026, 8, 17),
            subject=base.SubjectRef(kind=SubjectKind.AGENT, external_id="a", namespace="google"),
            model="",
            tokens=base.TokenCounts(),
            quantities={"vcpu_seconds": -1},
        )
