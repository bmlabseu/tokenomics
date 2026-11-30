"""The contract every non-CLI usage source implements.

CLI agents push: Claude Code exports OTLP from a laptop and the hook supplies
git context, so the subject is a person and the hard problem is attribution.
Everything here pulls instead -- a vendor or platform is asked, after the fact,
what was spent. The subject is often not a person at all, there is no session to
join to, and the grain is whatever the vendor felt like reporting.

So this is deliberately not the CLI abstraction with a different transport. Two
families, because they answer different questions:

    UsageProvider         "what did this account spend with this vendor"
                          Anthropic Admin, OpenAI, DeepSeek, Mistral, Moonshot,
                          LiteLLM. Subject is usually a person or an API key.

    ManagedAgentProvider  "what did this deployed agent cost to run"
                          Bedrock AgentCore, Vertex Agent Engine, Azure AI
                          Foundry. Subject is a declared agent, not a person.

A provider declares what it can report rather than being asked to fake it. Two
vendors will never agree on grain, and a connector that pads missing dimensions
with zeros turns "we cannot see this" into "this is zero", which is the failure
this codebase spends most of its effort avoiding.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum

# --------------------------------------------------------------------------
# What a row is about
# --------------------------------------------------------------------------


class SubjectKind(StrEnum):
    """Who or what incurred the cost. See docs/subject-model.md.

    The split is not cosmetic: a PERSON row is personal data with a retention
    clock and an identity confidence, an AGENT row is neither. Mixing them is
    how a works-council conversation gets lost.
    """

    PERSON = "person"
    # A named deployment. Identity is declared by whoever deployed it, so there
    # is coverage to measure but no confidence to grade.
    AGENT = "agent"
    # Automation credentials with no human behind them: CI keys, service
    # accounts. Real spend, no person to bill it to.
    MACHINE = "machine"
    # A total the vendor refuses to break down: a workspace or org-wide figure
    # with no actor in it at all. Distinct from MACHINE, which is a specific
    # credential -- an aggregate has no subject, so there is nothing to resolve
    # to a developer and nothing personal to retain. Keeping it separate is what
    # lets the retention rule stay a property of the kind.
    AGGREGATE = "aggregate"


class BillingMode(StrEnum):
    """Whether a figure is money that actually moved.

    A seat-based plan already paid for the tokens. Reporting that usage as spend
    double-counts the invoice; suppressing it loses the answer to "is this seat
    worth it". So it is counted and labelled, never silently folded in with
    metered spend.
    """

    # Pay-as-you-go. The number is incremental money.
    METERED = "metered"
    # Covered by a subscription seat. Notional: priced for comparison, but it
    # is not on any invoice.
    SUBSCRIPTION = "subscription"
    # Drawn against a prepaid commitment. Money moved, but earlier.
    COMMITTED = "committed"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class SubjectRef:
    """A provider's own name for whoever spent the money.

    Deliberately the raw vendor value. Resolving it to a Developer is the
    identity spine's job, and a connector that guesses corrupts the spine.
    """

    kind: SubjectKind
    # Whatever the vendor gave: email, api key name, agent id, ARN.
    external_id: str
    # Which namespace external_id lives in, so two vendors' ids never collide.
    namespace: str
    display_name: str = ""

    def __post_init__(self) -> None:
        if not self.external_id:
            raise ValueError("SubjectRef needs an external_id; use __unassigned__ if unknown")


@dataclass(frozen=True, slots=True)
class TokenCounts:
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_creation: int = 0
    reasoning: int = 0

    @property
    def total(self) -> int:
        return self.input + self.output + self.cache_read + self.cache_creation


@dataclass(frozen=True, slots=True)
class UsageRecord:
    """One provider row, normalised but not yet priced or resolved.

    `cost_vendor_micros` is what the vendor claims. It is a reconciliation
    input and never the displayed figure (CLAUDE.md invariant 5); the product's
    number is derived from our own dated price table.
    """

    day: date
    subject: SubjectRef
    model: str
    tokens: TokenCounts
    billing_mode: BillingMode = BillingMode.UNKNOWN
    cost_vendor_micros: int | None = None
    # Billed quantities that are not tokens, in micro-units of the named unit.
    #
    # Managed agent platforms mostly do not meter tokens: Vertex Agent Engine
    # bills vCPU-seconds and GiB-seconds, Bedrock AgentCore bills CPU-hours and
    # GB-hours. Without somewhere to put those, the only exact per-agent meter
    # those platforms expose is unrepresentable and their cost can never be
    # derived -- which would leave the managed-agent half of the product unable
    # to answer its one question.
    #
    # Micro-units for the same reason money is micros: a float accumulated over
    # a month of per-second samples drifts visibly. So 1.5 vCPU-seconds is
    # {"vcpu_seconds": 1_500_000}.
    quantities: dict[str, int] = field(default_factory=dict)

    # Free-form provider dimensions worth keeping: workspace, region, service
    # tier, deployment. Kept bounded -- these become columns or labels, and an
    # open-ended map is an unbounded cardinality risk.
    dimensions: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.cost_vendor_micros is not None and self.cost_vendor_micros < 0:
            raise ValueError("Vendor cost cannot be negative; a credit is not a usage row")
        for unit, amount in self.quantities.items():
            if amount < 0:
                raise ValueError(f"Quantity {unit!r} is negative; a meter does not run backwards")


# --------------------------------------------------------------------------
# What a provider can and cannot see
# --------------------------------------------------------------------------


class Capability(StrEnum):
    """Declared per provider so the UI never promises a dimension that is absent.

    Anthropic's cost report cannot group by account, only usage can -- so
    per-person cost is always derived, never vendor-reported. A provider that
    lied about PER_SUBJECT_COST here would produce a per-developer invoice
    column that is quietly wrong.
    """

    PER_SUBJECT_USAGE = "per_subject_usage"
    PER_SUBJECT_COST = "per_subject_cost"
    PER_MODEL = "per_model"
    HOURLY = "hourly"
    TOOL_OUTCOMES = "tool_outcomes"
    # Reports which plan the actor is on, so seat-covered usage can be labelled.
    BILLING_MODE = "billing_mode"
    # Figures are revised after the fact and must be re-fetched, not appended.
    RESTATES = "restates"


@dataclass(frozen=True, slots=True)
class Window:
    start: date
    end: date

    def __post_init__(self) -> None:
        if self.end < self.start:
            raise ValueError(f"Window ends before it starts: {self.start}..{self.end}")


@dataclass(frozen=True, slots=True)
class ProbeResult:
    """Whether a credential works, in the shape the onboarding UI renders.

    A bare False sends an admin to a support queue. `hint` is the difference
    between "it failed" and "this key is an API key, not an admin key".
    """

    ok: bool
    hint: str = ""
    detail: dict[str, str] = field(default_factory=dict)


class ProviderError(Exception):
    """A provider failed in a way worth surfacing rather than retrying blindly."""


class CredentialError(ProviderError):
    """Rejected credentials. Never retried -- retrying a bad key just locks it."""


class RateLimited(ProviderError):
    def __init__(self, retry_after_seconds: int = 60) -> None:
        super().__init__(f"Rate limited, retry in {retry_after_seconds}s")
        self.retry_after_seconds = retry_after_seconds


# --------------------------------------------------------------------------
# The contracts
# --------------------------------------------------------------------------


class BaseProvider(ABC):
    """Shared by both families. Never subclassed directly."""

    #: Stable identifier. Persisted on every row, so renaming one orphans data.
    key: str = ""
    display_name: str = ""
    #: Namespace for SubjectRef.external_id, so two vendors' ids never collide.
    namespace: str = ""
    capabilities: frozenset[Capability] = frozenset()

    #: Longest span a single upstream call accepts. Anthropic's daily report
    #: caps at 31 days; a backfill that ignores this silently truncates.
    max_window_days: int = 31

    def __init_subclass__(cls, **kwargs) -> None:
        super().__init_subclass__(**kwargs)
        # Abstract intermediates have no key; concrete ones must.
        if not getattr(cls, "__abstractmethods__", None) and cls.key:
            if not cls.namespace:
                raise TypeError(f"{cls.__name__} sets key but not namespace")
            _REGISTRY.setdefault(cls.key, cls)

    def supports(self, capability: Capability) -> bool:
        return capability in self.capabilities

    @abstractmethod
    def probe(self) -> ProbeResult:
        """Check the credential without pulling a full period."""

    def windows(self, window: Window) -> Iterator[Window]:
        """Split a request into spans the upstream API will actually accept."""
        from datetime import timedelta

        cursor = window.start
        step = timedelta(days=self.max_window_days)
        while cursor <= window.end:
            end = min(cursor + step - timedelta(days=1), window.end)
            yield Window(cursor, end)
            cursor = end + timedelta(days=1)


class UsageProvider(BaseProvider):
    """A vendor asked what an account spent.

    Implementors: Anthropic Admin, Anthropic Enterprise, OpenAI, DeepSeek,
    Mistral, Moonshot, LiteLLM.
    """

    @abstractmethod
    def fetch(self, window: Window) -> Iterable[UsageRecord]:
        """Yield normalised rows for the window.

        Chunk with `self.windows(window)`. Raise rather than returning partial
        data: a short read that looks like a complete one is a spend drop
        nobody notices.
        """


@dataclass(frozen=True, slots=True)
class AgentRef:
    """A deployed agent, as its platform names it.

    Not a person and not personal data. The name is expected to carry the
    meaning -- if a deployment is called `invoice-triage`, that is the
    attribution, and no identity resolution is needed or wanted.
    """

    external_id: str
    display_name: str = ""
    # Where it runs: account, project, region, deployment id.
    placement: dict[str, str] = field(default_factory=dict)

    def as_subject(self, namespace: str) -> SubjectRef:
        return SubjectRef(
            kind=SubjectKind.AGENT,
            external_id=self.external_id,
            namespace=namespace,
            display_name=self.display_name,
        )


class ManagedAgentProvider(BaseProvider):
    """A platform that runs agents on the customer's behalf.

    Implementors: AWS Bedrock AgentCore, Google Vertex AI Agent Engine, Azure AI
    Foundry Agent Service.

    Split from UsageProvider because the questions differ. A person's spend is
    attributed backwards from telemetry to a human with a confidence grade; a
    managed agent declares what it is up front, and the open question is
    coverage -- whether every deployed agent is being reported at all.
    """

    @abstractmethod
    def discover(self) -> Iterable[AgentRef]:
        """List deployed agents.

        Separate from fetch() so an agent with no spend still appears. A
        deployment that costs nothing this month is a coverage fact, not an
        absence.
        """

    @abstractmethod
    def fetch(
        self, window: Window, agents: Iterable[AgentRef] | None = None
    ) -> Iterable[UsageRecord]:
        """Yield usage for the given agents, or all discovered ones."""


# --------------------------------------------------------------------------
# Registry
# --------------------------------------------------------------------------

_REGISTRY: dict[str, type[BaseProvider]] = {}


def register(cls: type[BaseProvider]) -> type[BaseProvider]:
    """Explicit registration, for providers defined outside this package."""
    if not cls.key:
        raise TypeError(f"{cls.__name__} needs a key")
    _REGISTRY[cls.key] = cls
    return cls


def get(key: str) -> type[BaseProvider]:
    try:
        return _REGISTRY[key]
    except KeyError:
        raise ProviderError(f"Unknown provider {key!r}. Known: {sorted(_REGISTRY)}") from None


def available(kind: type[BaseProvider] | None = None) -> list[type[BaseProvider]]:
    return sorted(
        (c for c in _REGISTRY.values() if kind is None or issubclass(c, kind)),
        key=lambda c: c.key,
    )


def utc_day(moment: datetime) -> date:
    """Vendors bucket in UTC. Converting to local time shifts a day's spend."""
    return moment.date()
