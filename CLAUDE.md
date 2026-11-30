# Working on Tokenomics

Tokenomics measures what AI coding agents actually cost, and attributes that cost to the
developer, repository and **pull request** that produced it.

Read this before changing anything. Most of it exists because a plausible-looking
alternative is wrong in a way that produces no error — just quietly incorrect numbers
on a page someone makes a budget decision from.

---

## Attribution of your work

**Never attribute commits or pull requests to Claude, or to any other agent.**

Concretely, when committing or opening a PR in this repository:

- No `Co-Authored-By: Claude` (or any agent) trailer.
- No `Claude-Session:` trailer or session URL.
- No `🤖 Generated with …` line, no "Assisted-by:", no agent name in the body.
- No agent branding in PR titles, descriptions or review comments.

If a trailer or attribution line has already been added, strip it before the commit
lands. If you notice one in a commit you are amending, remove it.

**Why.** Work submitted here is the responsibility of the human who submitted it.
An agent is a tool, like an editor or a compiler; we do not credit those in the commit
log either, and crediting them here would blur who is accountable for a change. A
reviewer needs to know who to ask about a line of code, and the answer is always a
person.

> Note the deliberate asymmetry with the product: `agent/managed-settings.json` sets
> Claude Code's `attribution` keys so that **our customers'** commits and PRs carry a
> marker. That is a product feature — an independent corroboration signal for their
> attribution data, which they opt into. It is not a statement about authorship, and it
> does not apply to this repository.

---

## Orientation

Four things, and the boundaries between them are load-bearing:

| Where | What | Notes |
|---|---|---|
| `agent/` | What runs on a customer's developer machines | Zero-dependency, must never break a session |
| `backend/` | Django: OTLP receiver, control plane, analytics API | ASGI in production |
| `clickhouse/` | The fact store schema | Append-only; never the source of truth for config |
| `web/` | Vue 3 SPA | |

**Postgres is the control plane. ClickHouse is the fact store.** Anything a human edits
lives in Postgres. Anything measured lives in ClickHouse. Nothing that is edited in the
UI should ever be read back from ClickHouse as truth.

### Commands

```bash
make venv        # virtualenv + dependencies
make up          # postgres, redis, clickhouse
make migrate     # Postgres schema
make ch-migrate  # ClickHouse schema
make test        # the suite
make check       # what CI runs: lint + format + tests
make dev         # API on :8000
```

Run `make check` before you consider anything finished.

---

## Invariants

These are not style preferences. Breaking one produces wrong numbers or a security
hole, usually silently.

**1. Tenant identity comes from the credential, never the payload.**
`OTEL_RESOURCE_ATTRIBUTES` is a plain string in a settings file on a developer's laptop.
Anything it claims about identity is an assertion by an untrusted party. The decoder
deletes any client-supplied `tenant.id` and stamps the one derived from the ingest key.
There is no `?tenant=` parameter anywhere, and there never will be.

**2. Every analytical query goes through `TenantQuery`.**
It refuses SQL that does not bind `{tenant_id:String}`, refuses an interpolated tenant
filter, and overwrites any caller-supplied `tenant_id`. Do not call
`clickhouse_connect` directly. A query that forgets tenant scoping must fail in a unit
test, not in production.

**3. A foreign tenant gets 404, never 403.**
A 403 confirms the organisation exists, which turns the URL space into a customer-name
oracle. `backend/tests/test_tenant_isolation.py` sweeps every route automatically — if
you add an endpoint, it is covered without you doing anything.

**4. Money is integer micros. Never a float.**
Float accumulation over millions of rows drifts visibly on a page a CFO reads.

**5. Cost is derived, not ingested.**
`cost_usd_derived_micros` is the product's number, computed from our own dated pricing
table. `cost_usd_vendor_micros` is a reconciliation input and is **never** the displayed
figure. Claude Code's `cost_usd` is a client-side estimate from a price table baked into
the binary, and most other agents emit no cost at all.

**6. Every metric ships in an envelope.**
`{value, unit, attribution: {...}, estimated, suppressed}`. A bare number in a response
becomes an unmarked number in the UI, and an unmarked number is a claim we cannot back.
`estimated` and `attribution` are orthogonal — a figure can be exact-attribution and
estimated-cost at once.

**7. Sessions are not single-branch.**
Developers switch branches mid-session, work across monorepos, and use worktrees.
Attributing a whole session to the branch it started on is the easiest way to produce
per-PR numbers that look right and are wrong. Cost is placed on the session *timeline*
by an ASOF join, not on the session as a whole.

**8. Suppression happens in SQL, not in Python.**
If a group is too small to report, its rows must never cross the ClickHouse boundary
into the web process. "The frontend does not render it" is not a control, and it is not
what was agreed with a works council.

**9. Never collect prompt or code content.**
`OTEL_LOG_USER_PROMPTS`, `OTEL_LOG_TOOL_CONTENT` and friends stay off, and the decoder
strips those attributes again at the boundary in case a developer turned them on
locally. This is a positioning asset, not just a compliance one — say so in the docs.

**10. The hook must never break a developer's session.**
`agent/hooks/cc_context.py` is stdlib-only, bounded on every external call, spools to
disk, uploads from a detached process, and exits 0 unconditionally. A telemetry hook
that can fail a tool call is worse than no telemetry.

**11. Shared and unattributed cost are rows, not nulls.**
Follow OpenCost's vocabulary: `__unallocated__` (measured but no attributing link),
`__shared__` (deliberately spread), `__idle__` (paid for, not consumed — seats,
subscriptions). Modelling them as rows makes "sum of parts == invoice" a testable
invariant instead of an aspiration.

**12. Compute share coefficients over the unfiltered set.**
If a dashboard is filtered to one team and you redistribute shared cost *after*
filtering, that team absorbs the whole company's shared cost and its number changes
depending on what else is on screen. Compute coefficients across everything, bin the
filtered-out portion into `__filtered__`, then drop it.

**13. Failures are retryable, never silent.**
Queue full or a dependency down returns 503 with `Retry-After`; over quota returns 429.
The OTLP exporter retries both, so data waits in the laptop's buffer. A 500 here is
invisible data loss, because Claude Code drops telemetry quietly on export failure by
design.

---

## Conventions

**Comments explain why, not what.** The code says what it does. A comment earns its
place by recording the reasoning that is not recoverable from reading it — a constraint,
a trade-off, a failure mode we hit. If a comment restates the line below it, delete it.

**Tests to write first**, in priority order: cross-tenant isolation, webhook signature
verification, the attribution ladder (especially branch-switch-mid-session — that is the
correctness claim the whole product rests on), repo-key normalisation, policy
suppression.

**Use testcontainers for ClickHouse.** Mocking it gives false confidence about exactly
the things that break: `FINAL`, ASOF joins, `AggregateFunction` states.

**`normalize_repo_key` has two implementations that must agree byte-for-byte** — one in
`backend/vcs/`, one in the standalone hook. They never talk to each other; if they
disagree by a trailing slash, sessions silently fail to join to repositories and the
product looks broken with no error anywhere. There is a shared golden-fixture file. Both
suites load it.

**Do not add a dependency without a reason you would defend in review.** The hook may
have none at all.

## Licence policy

We ship AGPL-3.0. Before copying code from another project, check its licence.

**Never copy from, and never add as a dependency:**

| Project | Licence | Why |
|---|---|---|
| clawvisor | Elastic License 2.0 | Forbids offering the software as a hosted service — directly incompatible with both AGPL and our cloud |
| Sentry | BSL 1.1 / FSL | Not open source. The most tempting one to lift feature-flag code from; don't |
| Komiser | Elastic License 2.0 | Same prohibition |

**Never read the `ee/` or `enterprise/` trees** of PostHog, SigNoz, Langfuse or LiteLLM.
Their cores are MIT/Apache and fine; those directories are proprietary, and this is a
contamination risk more than a licensing question.

**Freely usable:** Apache-2.0 (OpenCost, DevLake, OpenMeter, Helicone, Bifrost,
OpenLLMetry, Backstage, NetBox), MIT (splitrail, LiteLLM core, PostHog core), AGPL-3.0
(Lago, Plausible — same licence, vendorable). GPL-3.0 works one way only: GPL code may
go into an AGPL work, not the reverse.

Reading a licence-incompatible project to understand an idea is fine. Copying its code
is not, and neither is paraphrasing it closely enough that provenance is arguable.

---

## Open-core boundary

This repository is the open-source product (AGPL-3.0). Commercial features live in a
separate private repository and are loaded as an overlay — they do not exist here.

**Cloud-only, for now:** SSO (SAML/OIDC) and social login. The open version has local
accounts.

When adding a feature, the default is that it belongs **here**. The attribution engine
in particular must stay open and inspectable: trust in the number is the actual buying
criterion, so gating the thing people doubt would be self-defeating. Gate on operational
and compliance surface — SSO, audit logs, RBAC depth, retention controls, managed
hosting — not on the measurement itself.

Never import from the private overlay here, and never reference it by path. The public
repo must build and run standalone.
