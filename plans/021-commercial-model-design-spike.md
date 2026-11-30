# Plan 021: A written design for plans, seats and metering exists, and the founder's open pricing questions are listed

> **Executor instructions**: Follow this plan step by step. Run every
> verification command and confirm the expected result before moving to the
> next step. If anything in the "STOP conditions" section occurs, stop and
> report — do not improvise. When done, update the status row for this plan
> in `plans/README.md` — unless a reviewer dispatched you and told you they
> maintain the index.
>
> **Drift check (run first)**: `git diff --stat 2769e24..HEAD -- backend/otlp/quota.py backend/tenants/models.py backend/accounts/models.py backend/features/__init__.py backend/plugins.py backend/attribution/periods.py site/index.html web/src/stores/session.ts`
> If any in-scope file changed since this plan was written, compare the
> "Current state" excerpts against the live code before proceeding; on a
> mismatch, treat it as a STOP condition.

## Status

- **Priority**: P2
- **Effort**: M (a design spike: reading, one document, no product code)
- **Risk**: LOW — the deliverable is a document; the risk is in the decisions it recommends, which is why they are recommendations with trade-offs, not a build
- **Depends on**: none
- **Category**: direction
- **Planned at**: commit `2769e24`, 2026-08-27

## Why this matters

The marketing site sells three priced tiers — €7,99/seat (≤3 seats),
€14,99/seat (3+), and a pooled 25k agent requests per seat per month with
€4,99 per additional 100k — and the codebase has no plan, seat, meter, trial
or payment concept at all. The rate limiter says so in its own comment
("Plan lookup goes here once billing exists"), and the only usage counters
that exist expire from Redis after 48 hours, before any billing period
closes. A hosted launch therefore cannot invoice, cannot enforce the ≤3-seat
boundary, and cannot count the pooled requests it charges overage on.

Building this without a design would be worse than not building it: "what is
a seat" is a pricing decision disguised as a schema decision, and in a
product whose entire pitch is a defensible number, an invoice a customer can
dispute is the one thing the code must not produce. This plan produces the
design, grounded in what the code already models, and a short list of
questions only the founder can answer. **It builds nothing.**

## Current state

- `site/index.html:393-465` — the pricing section (source of truth for the offer as marketed).
- `site/README.md:24-31` — which figures are confirmed and which are placeholders.
- `backend/tenants/models.py:13-39` — `Tenant`; `:338-370` — `DeveloperPlan` (a developer's *vendor* billing arrangement — Anthropic Pro/Max/Team — as dated history).
- `backend/pricing/models.py:163-190` — `SeatPrice` (what an *Anthropic* seat costs, for seat-value reporting).
- `backend/identity/plans.py` — records vendor `customer_type`/`subscription_type` per developer.
- `backend/otlp/quota.py:52-97` — the ingest rate limiter and the "plan lookup goes here" hook; `:99-140` — `ingest_stats` counters (48 h TTL).
- `backend/accounts/models.py:89-97` — `Role`, including an unused `BILLING` role.
- `backend/attribution/periods.py:104-190` — monthly close machinery (`period_bounds`, `close_period`, `ClosedPeriod` append-only) — the model for an immutable monthly meter.
- `backend/features/__init__.py`, `backend/config/settings/base.py:95-110`, `backend/plugins.py:1-40` — feature flags and the plugin contract the cloud overlay uses.
- `web/src/stores/session.ts:24-33` — `features`/`hasFeature()` exposed to the SPA and used by no component.

The offer as marketed (`site/index.html:412-461`, abbreviated):

```html
<h3>Solo &amp; small teams</h3>
<p class="plan__price"><b>&euro;7,99</b><span>/ seat / month</span></p>
<p class="plan__note">For solo developers and teams of up to three seats.</p>
…
<h3>Teams</h3>
<p class="plan__price"><b>&euro;14,99</b><span>/ seat / month</span></p>
<p class="plan__note">From three seats. The whole ledger, for the whole organisation.</p>
<ul class="plan__list">
  <li>Everything in Solo</li>
  <li>Team and works-council reporting controls</li>
  <li>Single Sign On &amp; SAML</li>
  <li>FOCUS 1.4 export to your FinOps stack</li>
</ul>
…
<h3>Managed agents</h3>
<p class="plan__price"><b>25k</b><span>agent requests / seat / month</span></p>
<p class="meter__terms">unlimited agents, pooled across the organisation<br />
then <b>&euro;4,99</b> per additional 100k requests</p>
```

What is confirmed (`site/README.md:27-31`):

> Pricing is per seat, per month: 7,99 EUR up to three seats, 14,99 EUR from
> three seats; the figures on the page are the source of truth and came from
> the founder directly. … The founder set the seat prices and the
> no-per-agent-fee shape; the 25k and 4,99 figures are unconfirmed placeholders.

The hook where a plan would be read (`backend/otlp/quota.py:87-97`):

```python
def _limits(tenant_id: int) -> tuple[int, int]:
    """Per-tenant limits, cached off the subscription record."""
    cached = cache.get(f"quota_limits:{tenant_id}")
    if cached:
        return cached

    # Plan lookup goes here once billing exists. Until then every tenant gets
    # the safety-valve default.
    limits = (DEFAULT_EXPORTS_PER_SECOND, DEFAULT_BURST)
    cache.set(f"quota_limits:{tenant_id}", limits, 300)
    return limits
```

and the counters that vanish (`quota.py:120-136`):

```python
        bucket = time.strftime("%Y%m%d%H", time.gmtime())
        pipe = redis.pipeline(transaction=False)
        key = f"ingest_stats:{tenant_id}:{bucket}"
        pipe.hincrby(key, f"{signal}_accepted", accepted)
        pipe.hincrby(key, f"{signal}_rejected", rejected)
        pipe.hincrby(key, f"{signal}_exports", 1)
        pipe.expire(key, 172800)
```

`Tenant` has no commercial fields (`backend/tenants/models.py:13-39`): `slug`, `name`, `shape` (`SOLO`/`ORGANISATION` — a *policy* posture asked at signup, not a plan), `anthropic_org_id`, `created_at`.

"Seat" already means something else in this product. `SeatPrice` (`backend/pricing/models.py:163-175`) is "what a subscription seat costs per month … Anthropic publishes Pro and Team seat prices"; `DeveloperPlan` (`tenants/models.py:338-352`) is "a developer's billing arrangement over a period" with the vendor; `SeatsView.vue` answers "which seats earned their money". A billable *Tokenomics* seat must not be confused with a vendor seat in names, tables or UI copy.

The immutable-period model to reuse (`backend/attribution/periods.py:144-160`):

```python
@transaction.atomic
def close_period(
    tenant: Tenant,
    period: date,
    *,
    facts: Iterable[SnapshotRow] | None = None,
    ch=None,
    database: str = "tokenomics",
    ruleset: AttributionRuleSet | None = None,
    closed_by=None,
) -> ClosedPeriod:
    """Snapshot a month's attributed facts and mark it immutable."""
    period = period.replace(day=1)
    ensure_open(tenant, period)
```

The open-core seam (`backend/plugins.py:1-33`):

```python
"""Plugin contract. Apache-2.0, not AGPL — see LICENSING.md.

A plugin is a Django app declaring an `tokenomics.plugin` entry point:

    [project.entry-points."tokenomics.plugin"]
    sso = "tokenomics_cloud.sso"
"""
class TokenomicsPluginConfig(AppConfig):
    ...
    # Flags this plugin implements. Core renders an upgrade affordance for any
    # declared-but-off flag, so the open build can advertise commercial features
    # instead of hiding them.
    provides_features: list[str] = []
```

Flags declared today (`backend/config/settings/base.py:95-110`): `organizations:sso`, `sso-enforce`, `scim`, `audit-log`, `domain-capture`, `extended-retention`, `scheduled-reports`, `white-label` (all `False`, cloud), and `social-login`, `api-keys`, `multi-repo` (`True`). `features.has(name, tenant)` consults plugin handlers first (`features/__init__.py:44-56`). The SPA exposes `hasFeature` (`web/src/stores/session.ts:32-33`) and nothing calls it (`grep -rn hasFeature web/src` → definition and export only).

CLAUDE.md "Open-core boundary": gate on operational and compliance surface,
never on measurement; the meter (a measurement) belongs in this repo; the
payment integration and billing UI may live in the private overlay.

## Commands you will need

| Purpose | Command | Expected on success |
|---|---|---|
| Confirm the flag list | `grep -n "organizations:" backend/config/settings/base.py` | 11 lines |
| Confirm `hasFeature` is unused | `grep -rn "hasFeature" web/src` | 2 hits, both in `session.ts` |
| Confirm no billing code exists | `grep -rin "stripe\|subscription_id\|plan_id\|trial" backend --include='*.py' \| grep -v "DeveloperPlan\|subscription_type\|billing_mode"` | no hits |
| Count developers seen in a window (for the seat-definition table) | see Step 3 | a SQL snippet through `TenantQuery` |
| Docs lint (prose) | `make lint` | unaffected (no Python changes) |

## Scope

**In scope** (the only files you should create or modify):
- `docs/commercial-model.md` (create)
- `plans/README.md` (status row)

**Out of scope** (do NOT touch):
- Every file under `backend/`, `web/`, `site/` — this is a spike. If the design needs a code change to be validated, describe it; do not make it.
- `site/index.html` pricing copy — the founder owns the numbers.

## Git workflow

- Branch: `advisor/021-commercial-model-spike`
- One commit: `docs: commercial model design spike`
- No AI attribution trailers. Do NOT push or open a PR unless the operator instructed it.

## Steps

### Step 1: Read the existing "seat" and "plan" vocabulary so the doc does not collide with it

Read `backend/tenants/models.py` (`Developer`, `DeveloperPlan`), `backend/pricing/models.py` (`SeatPrice`), `backend/identity/plans.py`, `backend/analytics/queries.py` (search `SEAT`) and `web/src/views/SeatsView.vue`. Write a "Vocabulary" section in the doc that reserves: **vendor seat** (existing meaning), **Tokenomics seat** (the new billable unit), **plan** (Tokenomics tier), **developer plan** (existing vendor arrangement — keep the name). Recommend that new models and tables carry the prefix `billing_` / `Billing*` so they never sort next to `DeveloperPlan`/`SeatPrice` in code search.

**Verify**: `grep -c "vendor seat\|Tokenomics seat" docs/commercial-model.md` → ≥ 4.

### Step 2: Seat definition — three candidates with the invoice-dispute risk of each

Write a table with rows:

| Definition | Source of truth | Counting query | Dispute risk |
|---|---|---|---|
| Member seat — every `Membership` | Postgres `accounts.Membership` | count rows | Low dispute, but undercounts: most measured developers never log in (README: the hook and telemetry are what a developer touches, the dashboard is for their manager). Charges for viewers, not for measured people. |
| Measured seat — distinct `developer_id` with ≥1 `fact_api_request` in the billing month | ClickHouse `fact_api_request` (via `agg_developer_daily`) | `uniq(developer_id)` per tenant per month, excluding `__unallocated__`/bot rows | Matches the value delivered; disputes come from identity resolution (one person → two developer ids until `identity` links them, see `backend/identity/resolution.py`) and from bots/service accounts (`identity/bots.py`). Needs a "billable developer" predicate. |
| Resolved-person seat — distinct identity `User` with measured spend | `identity.User` ↔ `UserAccount` | as above joined through the identity spine | Fairest; depends on resolution coverage, which the unresolved queue shows is incomplete; an unresolved account must still count (as its own seat) or customers are rewarded for not resolving. |

Recommend **measured seat** with the rule "an unresolved account counts as a
seat; two accounts resolved to one person count once; bots (`identity.bots`)
never count", and say why: it is the only definition that ties the price to
the thing the product measures, and it can be *shown* on the invoice (the
same rows the Developers page already renders).

Include the concrete ClickHouse query shape (bound through `TenantQuery`,
per CLAUDE.md invariant 2), e.g.

```sql
SELECT uniqExact(developer_id) AS seats
FROM tokenomics.agg_developer_daily
WHERE tenant_id = {tenant_id:String}
  AND day >= {start:Date} AND day < {end:Date}
  AND developer_id NOT IN ('__unallocated__', '__shared__', '__idle__')
```

and note that the tier boundary ("≤3 seats" vs "from three seats") must be
defined as *≤3 measured seats in the billing month* to be checkable, and that
a solo tenant (`Tenant.shape == SOLO`) is the natural "Solo" plan default but
must not be the *only* way to get the low tier.

**Verify**: the section exists with a three-row table and a SQL block.

### Step 3: The meter — durable, monthly, closed like a period

Specify (Postgres, core repo):

```python
class BillingMeter(models.Model):          # tenants app or a new `billing` app
    tenant = FK(Tenant)
    period = DateField()                    # first of month, like ClosedPeriod.period
    seats = PositiveIntegerField()          # measured seats (Step 2)
    agent_requests = BigIntegerField()      # count of fact_api_request rows where subject_type == agent (docs/subject-model.md) — 0 until DIR-04 lands
    person_requests = BigIntegerField()
    computed_at = DateTimeField()
    closed_at = DateTimeField(null=True)    # set by the monthly close; a closed meter is append-only like ClosedPeriod
    source_digest = CharField()             # digest of the rows counted, mirroring periods.digest()
    class Meta: unique_together = [("tenant", "period")]
```

Fed by a beat task (`billing.tasks.roll_meters`, hourly, per tenant, current
month only) that recomputes from ClickHouse rollups through `TenantQuery`,
and closed on the 2nd of the following month by the same mechanism as
`attribution.periods.close_period` (reuse `period_bounds`/`ensure_open`
semantics; do not import the attribution models). State explicitly that
`ingest_stats` in Redis is an operational counter, not a billing input, and
should stay that way.

**Verify**: section exists; it names the beat cadence and the close day.

### Step 4: Plan and subscription records, and what `quota._limits()` reads

Specify `BillingPlan` (code: `solo`, `teams`; `seat_price_eur_cents`;
`included_agent_requests_per_seat`; `overage_eur_cents_per_100k`;
`exports_per_second`, `burst` — the two numbers `_limits()` returns) and
`BillingSubscription` (tenant, plan, `status` ∈ trialing/active/past_due/
cancelled, `trial_ends_at`, `current_period_start/end`, `external_ref` — the
payment provider's id, opaque to core). `_limits()` reads
`BillingSubscription` → plan → `(exports_per_second, burst)`, keeping the
300 s cache; a tenant with no subscription keeps the safety-valve default
(self-hosted must never be throttled by an absent plan).

Trial/expiry semantics: `trialing` for 14 days after signup on the hosted
product; `past_due` keeps ingest and read access for 14 days then read-only
(never drop telemetry silently — CLAUDE.md invariant 13's spirit); the
self-hosted build has no subscription row and none of this applies.

**Verify**: section exists; it states the no-subscription default.

### Step 5: Where the payment integration lives, and the core ↔ overlay contract

Write the boundary: core owns `BillingMeter`, `BillingPlan`,
`BillingSubscription`, the meter task, `quota._limits()` and a **read-only**
`GET /api/v1/orgs/{slug}/billing` (seats this month, included/used agent
requests, plan, status; admin/owner and the existing `Role.BILLING`). The
private overlay (an `tokenomics.plugin` app, `backend/plugins.py`) owns the payment
provider: checkout, portal, invoices, and a webhook that updates
`BillingSubscription.status`/period from provider events. List the exact
hooks core must expose for that: a `billing.subscription_changed` signal or a
small `billing.api.set_subscription(tenant, plan_code, status, period, external_ref)`
function, and a `FeatureHandler` (`features.add_handler`) that answers
`organizations:*` flags from the subscription's plan. Note Stripe as the
default candidate and why (EU invoicing/VAT handled, usage-based prices
supported), without committing.

**Verify**: section names both the core function and the overlay's
responsibilities.

### Step 6: The conversion surface — `FeatureGate`

Specify the small Vue component the open build needs so the flag plumbing
finally does something: `<FeatureGate flag="organizations:sso">` renders its
slot when `session.hasFeature(flag)` is true, otherwise a locked panel with
"Available on Tokenomics Cloud" and a link. List the panels to wrap in
`SettingsView.vue` (the five identity flags) and note that
`TokenomicsPluginConfig.provides_features` should feed `/api/v1/me` so the SPA can
tell "off because not installed" from "off because not entitled". Mark this
as the one piece of *code* the spike recommends building first, because it
is S-sized and independent of every pricing decision.

**Verify**: section exists and names `hasFeature` and `provides_features`.

### Step 7: Open questions for the founder

A numbered list, each with a recommended default:

1. Confirm 25k requests/seat/month and €4,99/100k, or replace them (site/README.md says placeholders).
2. Is a "request" one `fact_api_request` row (one model call) or one agent turn? Recommend one row — it is what exists and what DIR-04's agent facts will share.
3. Does the Solo tier require `Tenant.shape == SOLO`, or only ≤3 measured seats?
4. Is an unresolved account a billable seat? Recommend yes (see Step 2).
5. Trial length and past-due grace (recommend 14 + 14 days).
6. Which flags are Teams-only vs Cloud-only (SSO is listed under Teams on the site but is cloud-only in CLAUDE.md — the site and the flag table disagree today).
7. Annual billing / currency (site says EUR only).

**Verify**: `grep -c "^[0-9]\." docs/commercial-model.md` → ≥ 7 in that section.

### Step 8: Assemble the document

`docs/commercial-model.md` sections in order: Status banner ("Design; nothing
here is implemented as of 2769e24"), Why, Vocabulary, Seat definition, Meter,
Plans and subscriptions, Payment boundary, FeatureGate, Open questions,
Migration/rollout order (FeatureGate → meter → plan records → overlay), and
"What this does not decide". Match the voice of `docs/subject-model.md`:
short declarative paragraphs, why before what, tables where a comparison is
the point.

**Verify**: `grep -n "^## " docs/commercial-model.md` → the eleven headings above in order; `wc -l docs/commercial-model.md` → between 150 and 350.

## Test plan

Documentation only; there are no code tests. The verification is the heading
list, the greps above, and one reviewer (the founder) answering the open
questions in the PR thread.

## Done criteria

- [ ] `docs/commercial-model.md` exists with the eleven headings in order
- [ ] `git status --short` shows only `docs/commercial-model.md` and `plans/README.md`
- [ ] `make lint` and `make web-check` unaffected (no code changed)
- [ ] The seat-definition table has three rows and a recommendation
- [ ] The document states that self-hosted tenants without a subscription keep the safety-valve quota
- [ ] `plans/README.md` status row updated

## STOP conditions

Stop and report back (do not improvise) if:

- Any billing/plan/subscription model already exists in `backend/` (the grep in "Commands" returns hits) — the spike's premise is wrong.
- `quota._limits()` no longer contains the "Plan lookup goes here" hook.
- You find yourself writing product code or a migration — this plan forbids it; describe the change in the doc instead.
- The site pricing section has changed materially from the excerpt (numbers or tier boundaries): use the live numbers and flag the discrepancy in the doc's status banner.

## Maintenance notes

- Plans 016–019 (connectors/reconciliation, identity console, monthly close, members) and 020 (code-host onboarding) are what make a paid tier worth paying for; the FeatureGate from Step 6 is the affordance that advertises them.
- DIR-04 (agent spend into ClickHouse, `docs/subject-model.md`) is a prerequisite for the agent-request half of the meter; until it lands `agent_requests` is 0 and the doc must say so.
- When the founder answers the open questions, turn Steps 3–5 into build plans (`billing` app, meter task, `/billing` endpoint) — each S–M.
