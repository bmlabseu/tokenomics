# Commercial model: plans, seats and metering

## Status

Phase 1 implemented: `backend/billing/` (`BillingPlan`, `BillingSubscription`,
`BillingMeter`), the daily `roll_meters`/monthly `close_previous_billing_period`
beat tasks, `quota._limits()` reading the subscribed plan, the
`BillingFeatureHandler`, the read-only `GET /orgs/{slug}/billing` API and its
Settings panel, and `billing.events.apply_subscription_event` as the one door
the private overlay's payment webhook calls through. Every open question below
that phase 1 needed an answer for is marked `# DECISION(default)` at its call
site (`backend/billing/models.py`, `backend/billing/meter.py`,
`backend/billing/management/commands/provision_plans.py`) rather than
resolved in this document — each is still the founder's call to overturn, and
overturning one is a data migration, not a design change. Checkout, the
customer billing portal, invoice delivery and the payment-provider webhook
itself remain overlay work (see "Payment boundary" below); nothing in this
repository authenticates a payment provider.

## Why

The marketing site (`site/index.html:393-465`) sells three priced things: a
€7,99/seat/month tier for solo developers and teams up to three seats, a
€14,99/seat/month tier from three seats, and a pooled 25k-agent-request
allowance per seat per month with €4,99 per additional 100k requests
(`site/README.md:24-31` confirms the seat prices and the no-per-agent-fee
shape; the 25k and 4,99 figures are still placeholders). The codebase has no
plan, seat, meter, trial or payment concept at all. `backend/otlp/quota.py`
says so in its own comment: *"Plan lookup goes here once billing exists."*
The only usage counters that exist (`ingest_stats` in Redis) expire after 48
hours — before any billing period closes.

A hosted launch cannot invoice, cannot enforce the ≤3-seat boundary, and
cannot count the pooled requests it charges overage on. Building any of that
without a design would be worse than not building it: "what is a seat" is a
pricing decision disguised as a schema decision, and in a product whose whole
pitch is a defensible number, an invoice a customer can dispute is the one
thing the code must not produce. This document is that design, grounded in
what the code already models, plus a short list of questions only the
founder can answer.

## Vocabulary

The word "seat" and the word "plan" already mean something in this codebase,
and neither meaning is the billing one:

- **Vendor seat** (existing meaning): what `SeatPrice`
  (`backend/pricing/models.py:163-190`) prices — "what a subscription seat
  costs per month" on the *vendor's* (Anthropic's) side: Pro, Max, Team,
  Enterprise. `SeatsView.vue` answers "which vendor seats earned their
  money", i.e. whether a person's Pro/Max subscription paid for itself in
  attributed work.
- **Developer plan** (existing meaning, keep the name): `DeveloperPlan`
  (`backend/tenants/models.py:338-370`) is a developer's *vendor* billing
  arrangement over time — `billing_mode` (subscription/metered), `plan`
  (pro/max/team/enterprise), sourced from a vendor usage report or set by an
  admin (`backend/identity/plans.py`). It has nothing to do with what the
  developer's employer pays Tokenomics.
- **Tokenomics seat** (new, this document): the billable unit of *this* product —
  one person whose measured work this tenant is charged for. Defined below.
- **Plan** (new, this document, always qualified as **Tokenomics plan** or
  **billing plan** in prose): the tier a tenant is subscribed to — Solo or
  Teams — as sold on the site.

**Recommendation**: every new model, table and settings key introduced for
this billing surface should carry the `Billing` / `billing_` prefix
(`BillingPlan`, `BillingSubscription`, `BillingMeter`, app `billing`). Not for
elegance — so that `grep -rn Billing` or an editor's fuzzy file search never
returns `DeveloperPlan` or `SeatPrice` results by accident, and nobody spends
an afternoon rewriting a vendor-seat query because they found the word
"seat" and assumed it meant the invoice.

## Seat definition

Every candidate below defines an **Tokenomics seat**, never a vendor seat — the
tier boundary ("≤3 seats" vs "from three seats") and the invoice total both
depend on what counts as one. Three candidates, in increasing order of
correctness and decreasing order of ease:

| Definition | Source of truth | Counting query | Dispute risk |
|---|---|---|---|
| **Member seat** — every `Membership` | Postgres `accounts.Membership` | count rows | Low dispute mechanically (a row is a row), but **undercounts**: most measured developers never sign in to the product (the hook and Claude Code telemetry are what a developer touches day to day; the dashboard is for their manager, per the product's own framing). This definition charges for viewers, not for the people generating the spend being measured — the opposite of what the product's pitch claims to price. |
| **Measured seat** — distinct `developer_id` with ≥1 attributed request in the billing month | ClickHouse `agg_developer_daily` (rolled up from `fact_api_request`), read via `TenantQuery` | `uniqExact(developer_id)` per tenant per month, excluding reserved buckets | Matches the value delivered — you pay for people the product actually measured. Disputes come from identity resolution (one human can appear as two `developer_id`s until `identity.resolution` links them) and from bots/service accounts (`identity.bots`). Needs an explicit "billable developer" predicate to be defensible on an invoice. |
| **Resolved-person seat** — distinct identity `User` with measured spend, joined through the identity spine | `identity.User` ↔ `UserAccount`, joined to the measured set above | as above, joined through resolution | Fairest in principle — two accounts that are the same human are billed once. Depends on resolution coverage, which the existing unresolved-identity queue shows is incomplete today; an *unresolved* account must still count as its own seat, or a customer is financially rewarded for leaving accounts unlinked. |

**Recommendation: measured seat**, with the rule *"an unresolved account
counts as a seat; two accounts resolved to one person count once; bots
(`identity.bots.classify`) never count."* This is the only definition that
ties the price to the thing the product measures and displays, and it is the
only one that can be *shown* on the invoice using the same rows the
Developers page already renders — a customer who disputes the count can be
handed the exact list.

Concrete query shape, bound through `TenantQuery` per CLAUDE.md invariant 2
(no interpolated tenant filter, no direct `clickhouse_connect`):

```sql
SELECT uniqExact(developer_id) AS seats
FROM tokenomics.agg_developer_daily
WHERE tenant_id = {tenant_id:String}
  AND day >= {start:Date} AND day < {end:Date}
  AND developer_id NOT IN ('__unallocated__', '__shared__', '__idle__')
```

(`__unallocated__`, `__shared__`, `__idle__` are the reserved buckets in
`backend/attribution/buckets.py` — a row in one of them is measured spend
with no attributing developer, not a billable person.) A bot predicate
(`identity.bots.classify`) must additionally exclude any `developer_id` that
resolves to a bot/service account before counting; that predicate does not
exist yet and is one of the S-sized build items this document defers.

For the tier boundary specifically: **"≤3 seats" must mean ≤3 measured seats
in the billing month**, because that is the only version of the boundary a
tenant can check itself before being surprised by an upgrade, and the only
version support can verify from the same table a dispute would use. A solo
tenant (`Tenant.shape == Shape.SOLO`) is the natural default for the Solo
plan at signup, but `shape` is a reporting posture asked once and deliberately
frozen (see the comment on `Tenant.Shape.SOLO`) — it must not be the *only*
door into the low tier, or a tenant that later grows past 3 seats keeps a
posture that was never re-asked while quietly owing the Teams rate.

## Meter: durable, monthly, closed like a period

`ingest_stats` (`backend/otlp/quota.py:99-140`) is an hourly Redis hash with
a 48-hour TTL. It exists to answer "is this tenant's ingest healthy right
now", and it must stay that way — it is an **operational** counter, not a
billing input. A billing meter needs to survive a Redis restart, needs to be
queryable a year later for a dispute, and needs the same "closed and
immutable" property `attribution.periods.ClosedPeriod` already gives monthly
attribution snapshots. Reuse that shape rather than inventing a second one:

```python
class BillingMeter(models.Model):          # new `billing` app, or tenants app
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE)
    period = models.DateField()             # first of month, like ClosedPeriod.period
    seats = models.PositiveIntegerField()   # measured seats, per the definition above
    agent_requests = models.BigIntegerField()   # count of fact_api_request rows where
                                                 # subject_type == agent (docs/subject-model.md);
                                                 # 0 until DIR-04 lands agent facts into ClickHouse
    person_requests = models.BigIntegerField()
    computed_at = models.DateTimeField()
    closed_at = models.DateTimeField(null=True)  # set by the monthly close; append-only once set
    source_digest = models.CharField(max_length=64)  # mirrors periods.digest() over the counted rows

    class Meta:
        unique_together = [("tenant", "period")]
```

Fed by a beat task, `billing.tasks.roll_meters`, run **hourly** (matching the
cadence of the existing quota/read-rate tasks in `config/celery.py`), scoped
to the **current month only** per tenant, recomputing from the ClickHouse
rollups through `TenantQuery` — never accumulated incrementally, so a
restatement in the attribution layer (`attribution.restate`) is reflected the
next time the meter runs rather than requiring its own correction machinery.

**Closed on the 2nd of the following month**, by the same mechanism as
`attribution.periods.close_period`: reuse the `period_bounds` / `ensure_open`
semantics (a meter cannot be recomputed for a period already closed), and
compute `source_digest` the way `periods.digest()` hashes the counted rows,
so a closed meter can prove what it counted without re-querying ClickHouse.
Do **not** import the attribution app's models directly — `backend/audit/
models.py` sets the precedent, copying `attribution.models._AppendOnly`'s
shape rather than importing it, because the billing app has no reason to
depend on the attribution engine's lifecycle. `BillingMeter` should copy the
same append-only `save()`/`delete()` guard.

`ingest_stats` stays exactly as it is — a 48-hour operational signal for the
Prometheus dashboards (`backend/common/metrics.py`, e.g.
`tokenomics_otlp_exports_total`, `WRITER_ROWS_TOTAL`) already built for pipeline
health. Nothing about metering should touch it, and nothing about pipeline
health should depend on the meter existing.

## Plans and subscriptions, and what `quota._limits()` reads

Two more models, both core, both Postgres:

```python
class BillingPlan(models.Model):
    code = models.CharField(max_length=32, unique=True)   # "solo", "teams"
    seat_price_eur_cents = models.PositiveIntegerField()
    included_agent_requests_per_seat = models.PositiveIntegerField()
    overage_eur_cents_per_100k = models.PositiveIntegerField()
    exports_per_second = models.PositiveIntegerField()   # what _limits() returns today
    burst = models.PositiveIntegerField()                # as DEFAULT_EXPORTS_PER_SECOND/DEFAULT_BURST


class BillingSubscription(models.Model):
    class Status(models.TextChoices):
        TRIALING = "trialing", "Trialing"
        ACTIVE = "active", "Active"
        PAST_DUE = "past_due", "Past due"
        CANCELLED = "cancelled", "Cancelled"

    tenant = models.OneToOneField(Tenant, on_delete=models.CASCADE)
    plan = models.ForeignKey(BillingPlan, on_delete=models.PROTECT)
    status = models.CharField(max_length=16, choices=Status.choices)
    trial_ends_at = models.DateTimeField(null=True, blank=True)
    current_period_start = models.DateField()
    current_period_end = models.DateField()
    external_ref = models.CharField(max_length=200, blank=True)  # payment provider's id, opaque to core
```

`quota._limits()` (`backend/otlp/quota.py:87-97`) changes from "Plan lookup
goes here once billing exists" to an actual lookup: `BillingSubscription` →
`plan` → `(exports_per_second, burst)`, keeping the existing 300-second cache
verbatim (`cache.set(f"quota_limits:{tenant_id}", limits, 300)`). **A tenant
with no `BillingSubscription` row keeps the safety-valve default**
(`DEFAULT_EXPORTS_PER_SECOND`, `DEFAULT_BURST`) — this is not a fallback to
be tightened later, it is the permanent behaviour for the self-hosted, no-
billing-app-installed build, which must never be throttled by the absence of
a plan it was never asked to have.

Trial and expiry semantics:

- **`trialing`** for 14 days after signup on the hosted product.
- **`past_due`** keeps ingest and read access for 14 days, then moves to
  read-only (dashboards work, ingest is refused). Never a silent drop —
  CLAUDE.md invariant 13 ("failures are retryable, never silent") is written
  about queue backpressure, but the same spirit applies here: an ingest
  refusal for a past-due tenant must be a clear, retryable 4xx the exporter's
  own buffering can hold, not data quietly discarded.
- Self-hosted has no `BillingSubscription` row and none of the above applies
  — see the `_limits()` default above.

## Payment boundary: core vs. the private overlay

Per CLAUDE.md's open-core rule — gate on operational and compliance surface,
never on the measurement itself — the meter is measurement and stays here.
The payment relationship is neither measurement nor compliance surface; it is
commercial infrastructure, and it lives in the private overlay.

**Core owns:**

- `BillingMeter`, `BillingPlan`, `BillingSubscription` (the tables above).
- The `billing.tasks.roll_meters` beat task and the monthly close.
- `quota._limits()`, unchanged in shape, now reading `BillingSubscription`.
- A **read-only** `GET /api/v1/orgs/{slug}/billing` — seats this month,
  included vs. used agent requests, plan code, subscription status.
  Accessible to admin/owner and to the existing (currently unused)
  `Role.BILLING` role (`backend/accounts/models.py:89-97`) — this is the
  first feature that gives that role a reason to exist.

**The private overlay owns**, as an `tokenomics.plugin` app
(`backend/plugins.py:1-56`): checkout, the customer billing portal, invoice
generation/delivery, and a webhook endpoint that updates
`BillingSubscription.status` / period from provider events. Core must expose
exactly enough surface for that without knowing the overlay exists:

- A `billing.subscription_changed` signal, **or** a small function
  `billing.api.set_subscription(tenant, plan_code, status, period,
  external_ref)` that the overlay's webhook handler calls after verifying the
  provider's signature. Recommend the function — easier to test in isolation
  than a signal receiver registered by an optional app.
- A `FeatureHandler` (`features.add_handler`, `backend/features/__init__.py`)
  that answers the `organizations:*` flags from the subscription's plan —
  SSO on for Teams, off for Solo — registered by the overlay the same way any
  plugin's `AppConfig` would, following the existing handler-chain contract
  (`has()` tries handlers in registration order, falls through to default).

**Candidate payment provider: Stripe**, without committing — it handles EU
VAT/invoicing (relevant given the site is EUR-only today) and supports
usage-based prices natively, which matches the pooled-agent-request overage
shape. This is a recommendation for the overlay repository, not a decision
this document is positioned to make.

## FeatureGate: the conversion surface

`web/src/stores/session.ts:32-33` already exposes `hasFeature(name)` off
`/api/v1/me`'s resolved flags. As of this spike it is no longer unused: two
call sites already gate ad hoc — `AuditLog.vue` checks
`organizations:audit-log` to render a "not available" note, and
`SettingsView.vue` checks `organizations:api-keys` to show or hide the read
API key panel. Both call `session.hasFeature(...)` directly and each renders
its own fallback copy. That is exactly the pattern to consolidate before a
third call site invents a third fallback.

Recommend a small component, `<FeatureGate flag="organizations:sso">`, that
renders its default slot when `session.hasFeature(flag)` is true and
otherwise a locked panel — "Available on Tokenomics Cloud" plus a link — as a
named slot override for callers that need custom copy (the two existing call
sites can be migrated to it without behaviour change). Panels worth wrapping
in `SettingsView.vue`: the identity/organisation flags — SSO, SCIM,
domain-capture, audit-log, white-label — plus the two already gated ad hoc.

One more piece is needed for the gate to be honest: `/api/v1/me` should also
report, per flag, whether the *overlay app implementing it* is installed at
all (`TokenomicsPluginConfig.provides_features`), not just whether the tenant is
entitled to it — otherwise the SPA cannot tell "off, not entitled" (show the
upsell) from "off, this deployment never installed the plugin" (an upsell a
self-hosted install can never sell would be actively misleading).

**This is the one piece of code this spike recommends building first**: it is
S-sized, independent of every pricing decision below, and turns five flags
that currently do nothing into a working upgrade funnel the day it ships.

## Open questions for the founder

> **Decided 2026-09-01** (founder): 1. confirmed — 25k requests/seat/month
> included, €4,99 per additional 100k. 2. one request = one
> `fact_api_request` row. 3. Solo tier keys on measured seat count only.
> 4. an unresolved account is a billable seat. 5. 14-day trial, 14-day
> past-due grace. 6. SSO/SAML requires BOTH the cloud deployment AND the
> Teams tier; the site copy gains a "cloud" qualifier. 7. EUR, monthly
> only for v1. The code's `DECISION(default)` markers match these; they
> are now decisions, not defaults.

1. **Confirm 25k requests/seat/month and €4,99/100k, or replace them.**
   `site/README.md` marks both as unconfirmed placeholders; everything past
   this document's meter design (the overage calculation, the billing API's
   response shape) is parameterised by `BillingPlan`, so the numbers can
   change without a design change — but they need to be real before the
   meter can be tested against a real invoice.
2. **Is a "request" one `fact_api_request` row (one model call), or one agent
   turn?** Recommend one row: it is what exists today, and it is what
   DIR-04's agent-subject facts (`docs/subject-model.md`) will share, so the
   meter does not need a second definition when agent spend lands.
3. **Does the Solo tier require `Tenant.shape == SOLO`, or only ≤3 measured
   seats?** Recommend: only the seat count. `shape` is a reporting posture
   asked once at signup and deliberately frozen even as an org grows
   (`Tenant.Shape.SOLO`'s own comment); tying a price tier to it would make
   the price tier just as frozen, which is not what "from three seats" on
   the site implies.
4. **Is an unresolved identity account a billable seat?** Recommend yes (see
   Seat definition) — the alternative rewards a customer for leaving
   accounts unlinked.
5. **Trial length and past-due grace.** Recommend 14 days trialing + 14 days
   past-due-but-not-yet-read-only, matching the numbers used throughout this
   document; both are pure configuration on `BillingPlan`/deployment settings
   and cost nothing to change later.
6. **Which flags are Teams-only vs. Cloud-only?** The site lists SSO & SAML
   under the Teams tier; CLAUDE.md's open-core boundary lists SSO/SAML as
   cloud-only regardless of tier. These are not the same axis (tier vs.
   deployment target) and today they disagree on paper. This needs one
   resolved table — flag × (Solo/Teams) × (self-hosted/cloud) — before the
   `FeatureHandler` in the Payment boundary section can be written correctly.
7. **Annual billing and currency.** The site is EUR-only with no mention of
   an annual option; confirm both stay that way for v1, since `BillingPlan`
   as specified has no currency field and no annual price column.

## Migration and rollout order

1. **FeatureGate** (Step 6 above) — no dependency on any answer above, ships
   the upgrade-funnel affordance for plans 016–020's work immediately.
2. **Meter** (`BillingMeter`, `roll_meters`, the monthly close) — needs
   question 2 answered (request definition); does not need pricing numbers.
3. **Plan and subscription records** (`BillingPlan`, `BillingSubscription`,
   `quota._limits()` wired up, the read-only billing API) — needs questions
   1, 3, 5 answered.
4. **Overlay** (payment provider integration, checkout, webhook, invoices) —
   needs the core surface from step 3 to exist, and question 7.

Each of steps 2–4 is S–M sized as its own build plan once the founder's
answers land; this document is not that plan.

## What this does not decide

- The payment provider (Stripe is a candidate, not a decision).
- The exact wording or design of the upgrade-panel UI beyond "a locked panel
  with a link" — a design pass on top of the FeatureGate mechanism.
- Proration, refunds, or correcting an already-closed `BillingMeter` row — a
  mechanism analogous to `attribution.restate` is implied, not specified.
- Anything about the vendor seat / `SeatPrice` / `DeveloperPlan` reporting
  surface — unrelated to what a customer owes Tokenomics, out of scope here.
- Whether `agent_requests` billing activates automatically when DIR-04 lands,
  or needs its own plan and announcement — it is 0 until then, and this
  document takes no position on the moment it starts counting for money
  rather than just for the pooled-allowance UI.
