# Notifications: weekly digests and budget alerts

Two ways to hear from Tokenomics without opening the dashboard: a weekly summary
email, and a threshold alert on a scope's spend. Both are core — not gated
behind the cloud overlay — because the underlying attribution engine they
report on is core too.

## Concepts

- **`NotificationTarget`** — where something gets sent: an email address, a
  webhook URL, or a Slack incoming-webhook URL. A webhook target may carry a
  signing secret, encrypted at rest the same way every other stored
  credential in this codebase is (`connectors.secrets`).
- **`BudgetRule`** — "alert `target` once per `window` if `scope_kind`/`scope_key`'s
  spend crosses `threshold_usd_micros`." `scope_kind` is one of `org`, `team`,
  `repo` or `developer`; `scope_key` is blank for `org` and otherwise the
  team's external id, the repo key, or the developer's id.
- **`Notification`** — an append-only log of every delivery attempt, success
  or failure, fingerprinted by a digest of what was sent rather than storing
  the content a second time.

## The weekly digest

`notifications.tasks.send_weekly_digests` runs Monday 07:00 UTC and, for
every tenant with the `organizations:scheduled-reports` flag on (core
default: on) and at least one active email target, sends a summary of the
trailing seven days: total spend (metered and seat-covered, kept apart per
CLAUDE.md invariant 5), a per-team breakdown, and — only when the tenant's
`DataPolicy` allows individual reporting — a top-developers list.

The digest is built from `analytics.queries` directly: the same `Scope` and
`Window` objects `OverviewView` and `DeveloperListView` construct for the
dashboard, not a second query path. A `TEAM_ONLY` tenant's `Scope.individuals_allowed`
is `False` regardless of who configured the digest, so `developer_summary`
returns nothing and no developer's name or figure ever reaches an email —
this is exercised directly in
`backend/tests/test_notifications_clickhouse.py::test_a_team_only_tenant_gets_no_developer_names_in_the_digest`.

## Budget alerts

`notifications.tasks.evaluate_budgets` runs hourly and, per tenant, checks
every enabled `BudgetRule` whose current window (day/week/month, evaluated
against the calendar, not a rolling 24h/7d/30d) has not already fired. Spend
for a scope's current window is read from the same daily rollups the
dashboards read (`agg_developer_daily`, `agg_team_daily`, `agg_repo_daily`),
through `TenantQuery`. Once a rule fires, `last_fired_at` is stamped and the
rule stays quiet until a later evaluation finds it in a new window —
comparing against the window's *start date*, so a rule cannot both refire
every hour within the same day and also permanently silence itself once
triggered.

## Delivery

- **Email** goes through `common.mail.send` — fails silently by design (a
  notification must not be allowed to fail whatever triggered it), logging a
  warning on drop.
- **Webhook** POSTs a JSON body (`{"subject": ..., "body": ...}`) and, when
  the target has a secret configured, signs it: `X-Tokenomics-Signature: t=<unix
  timestamp>,v1=<hex hmac-sha256 of "timestamp.body">`. Retries on 429 and
  5xx with capped exponential backoff and jitter (five attempts, same shape
  as `connectors/retry.py`), and gives up with the failure recorded in the
  log rather than raising into the caller.
- **Slack** POSTs the same content as `{"text": "*subject*\nbody"}` to the
  configured incoming-webhook URL — no signing, because Slack's incoming
  webhooks carry their own unguessable-URL security model.

## API

All endpoints are mounted under `/api/v1/orgs/{slug}/settings/notifications/`
and admin-gated (`IsTenantAdmin`); every mutation is recorded through
`audit.record`.

| Method | Path | |
|---|---|---|
| GET, POST | `targets` | list / create a notification target |
| DELETE | `targets/{id}` | remove a target |
| GET, POST | `budgets` | list / create a budget rule |
| PATCH, DELETE | `budgets/{id}` | update (threshold, enabled, target) / remove a rule |
| POST | `budgets/{id}/test` | send one sample alert through the rule's target, without touching `last_fired_at` |
| GET | `log` | the delivery log, newest first, keyset-paginated like the audit trail |

The Settings screen's Notifications panel
(`web/src/components/settings/NotificationsPanel.vue`) is the UI for all of
the above.
