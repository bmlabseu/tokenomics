# Subject model: people and agents are different subjects

Tokenomics measures two kinds of AI spend. They share a cost fact and almost nothing else,
and forcing them into one shape makes both worse.

## The two subjects

| | **Person subject** | **Agent subject** |
|---|---|---|
| Example | A developer running Claude Code | `invoice-extractor` running in prod |
| Who spent it | Whoever was at the keyboard | A service you deployed and named |
| Identity is | **Inferred** — resolved from email, git author, VCS login, IdP subject | **Declared** — you chose the name |
| Attribution needs | repo, branch, pull request, session timeline | service, environment, owning team, customer |
| Hard problem | Which human, and which PR | Basically none — the name is the answer |
| Personal data | **Yes** | **No** |

## What follows from this

**Identity resolution is a person-side problem only.** The ladder in `identity/` —
VCS commit-author pairing, SAML external identities, noreply decoding, the unresolved
queue — exists because a developer's identity is scattered across systems that
disagree. A production agent needs none of it. Do not build a "resolve this agent to a
human" feature; the question is wrong. If someone wants to know who owns
`invoice-extractor`, that is an ownership lookup (CODEOWNERS, a service catalogue), not
identity resolution, and it resolves to a *team*.

**Privacy controls apply to the person side only.** `DataPolicy.reporting_granularity`,
`min_group_size`, SQL-level suppression, the works-council conversation — all of it is
about reporting on identified people. Agent spend has no GDPR dimension, so suppression
must not be applied to it. A team of two people gets suppressed; a service with two
agents does not.

**Attribution confidence means different things.** On the person side, confidence is
real and unavoidable: we are *inferring* which PR a session contributed to, and the
ladder records how. On the agent side there is nothing to infer — a request either
carried a service identity or it did not. So the agent side has *coverage* (did we
capture it) but not *confidence* (how sure are we of the link). Do not fake a
confidence level for agent spend to make the schema symmetric.

**Capture mechanisms have nothing in common.** The person side depends on a hook that
can read `cwd` on a laptop. A production agent has no laptop, no working directory and
no pull request. Its capture is a gateway, SDK instrumentation, or a provider billing
API. These are separate ingest paths that happen to write compatible rows.

## Two independent quality axes, not one

An earlier draft had a single `attribution` grade. That conflates two different
questions, and they factor cleanly:

- **`identity_coverage`** — did the spend arrive carrying a subject id? Binary. No
  inference is possible or appropriate. On the agent side this is the honest metric,
  and the remedy for a low number is instrumentation, not cleverness.
- **`ownership_confidence`** — how sure are we which team owns that subject? Graded.
  Declared attribute or catalog lookup is `exact`; CODEOWNERS is `inferred_strong`;
  dominant-committer is `inferred_weak`.

On the person side both collapse into one graded value, because the session id *is*
the subject and the uncertainty is entirely in the PR link.

## One physical table, two logical subjects

> **Status:** `subject_type` (`person` | `agent`), `agent_service`,
> `agent_environment`, `owning_team` and `customer` were added to
> `fact_api_request` in `clickhouse/migrations/0024_agent_subjects.sql` — the
> "one physical table, conditional columns" design below, not the
> `spend_fact`/`person_dim` naming this section originally sketched, but the
> same shape: a `LowCardinality(String)` discriminator, no side table, no
> JOIN on the org-wide rollup. `connectors.agent_spend.mirror_agent_spend`
> populates it from LiteLLM; `analytics.agents.agent_summary` reads it with
> no `min_group_size` floor, matching "privacy controls apply to the person
> side only" below. `person_dim` and the person/agent retention split in
> `tenants.DataPolicy` are still not implemented — both subjects share one
> retention triple today. Tracked as DIR-04 in `plans/README.md`; this is the
> part of DIR-04 that landed.

**Correction to an earlier draft, which said to avoid nullable columns and use
subject-specific side tables.** That is an OLTP instinct and it does not transfer to a
columnar store.

In ClickHouse a null column costs almost nothing — columns are stored separately, an
all-null `repo` on agent rows compresses to near zero, and a query that does not select
it never reads it. Side tables, meanwhile, cost a JOIN on every query, and
high-cardinality joins are ClickHouse's weakest operation. We would be trading free
storage for expensive query time on precisely the query that is the headline feature:
the org-wide rollup. A single wide fact table with conditional columns is also what
FOCUS and every cloud CUR do, for the same reason.

So:

- **Physical** — one `spend_fact` table. `LowCardinality(String)` for `subject_type`,
  `tool`, `provider`, `model`, `environment`. Sort key leads
  `(tenant_id, subject_type, toDate(ts), subject_id)` so filtering by subject is a
  prefix scan. A `Map` column for the long tail.
- **Logical** — enforce the split in Django: separate serializers, separate permission
  classes, separate query builders. This is where the separation earns its keep.
- **Presentation** — `person_spend_daily` and `agent_spend_daily` rollups for the two
  analyses, one union rollup for the org number.

The metric envelope is subject-agnostic and lives on the fact. Splitting the physical
tables would duplicate it, and `suppressed` in particular has to survive the union.

## Retention is the real reason to keep them separate

Better than any schema-aesthetics argument: **the two subjects have different lawful
retention periods.** Person facts default to 90 days with pseudonymous subject ids;
agent facts to 24 months. That is a legal distinction, not a modelling preference, and
it is what justifies the logical separation on its own.

Identity lives in exactly one place — a `person_dim` table mapping `subject_id` to
email, git author, VCS login and IdP subject. A GDPR erasure touches that table only;
the facts survive as pseudonymous, so erasing a departed employee does not perforate
the agent-side totals or the org rollup.

## Why this matters commercially

The two halves may not share a buyer. Developer agent spend is a VP Engineering
question; production agent spend is often FinOps or the product team. Modelling them as
one thing in the schema would not fix that, and modelling them as two makes it possible
to sell either half alone — which is the safer position until the research says
otherwise.
