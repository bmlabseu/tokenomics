# Plan 007: A webhook can never move a pull request backwards in time

> **Executor instructions**: Follow this plan step by step. Run every
> verification command and confirm the expected result before moving to the
> next step. If anything in the "STOP conditions" section occurs, stop and
> report — do not improvise. When done, update the status row for this plan
> in `plans/README.md` — unless a reviewer dispatched you and told you they
> maintain the index.
>
> **Drift check (run first)**: `git diff --stat 2769e24..HEAD -- backend/vcs/staging.py backend/vcs/webhooks backend/vcs/providers/convert.py backend/vcs/models.py backend/vcs/migrations backend/tests/test_staging.py backend/tests/test_gitlab_provider.py backend/tests/test_bitbucket_provider.py`
> If any in-scope file changed since this plan was written, compare the
> "Current state" excerpts against the live code before proceeding; on a
> mismatch, treat it as a STOP condition.

## Status

- **Priority**: P1
- **Effort**: M
- **Risk**: LOW — the only behaviour change is refusing to regress; needs one
  Django migration
- **Depends on**: none
- **Category**: bug (+ security: replay)
- **Planned at**: commit `2769e24`, 2026-08-27

## Why this matters

The per-PR attribution window is derived from the PR's `opened_at` and
`merged_at`/`closed_at` (`vcs/matching.py:86-89`: the window ends at
`merged_at or closed_at or now()` plus grace). Every provider explicitly does
not guarantee delivery order, and GitHub redelivers on purpose. Today the raw
store overwrites whatever it holds with whatever arrived last, and the convert
stage writes `state`/`merged_at`/`closed_at` unconditionally — so a delayed or
replayed `opened` delivery arriving after `merged` sets the PR back to `open`,
`merged_at=None`, and the window end jumps from the merge instant to `now()`.
That silently changes which sessions are billed to the PR. The same path is a
replay vector: a captured, validly-signed delivery can be resent at will
(GitLab's secret is a bearer header, so one capture replays forever).

After this plan: (1) a stored payload is only ever replaced by a *newer* one,
(2) each provider delivery id is recorded and a repeat is acknowledged without
reprocessing, (3) the four lifecycle transitions that move money have tests.

## Current state

- `backend/vcs/staging.py:71-95` — the overwrite:

  ```python
  def store(
      tenant: Tenant,
      record: RawRecord,
      *,
      provider: str,
      connection_id: int = 0,
      fetched_at: datetime | None = None,
  ) -> RawPayload:
      """Persist one raw record. Re-fetching the same entity updates it in place."""
      now = fetched_at or timezone.now()
      payload, _ = RawPayload.objects.update_or_create(
          tenant=tenant,
          provider=provider,
          connection_id=connection_id,
          endpoint=record.endpoint,
          external_id=record.external_id,
          defaults={
              "occurred_at": record.occurred_at or now,
              "fetched_at": now,
              "body": record.body,
          },
      )
      return payload
  ```

  `RawPayload` (`staging.py:19-52`) has `occurred_at` ("the entity's own
  timestamp where the payload carries one"), `fetched_at`, `body`, and a unique
  constraint `vcs_rawpayload_unique` on
  `(tenant, provider, connection_id, endpoint, external_id)`. The model is
  declared in `staging.py` with `app_label = "vcs"` (it is imported from
  `vcs.apps.ready()`, not `vcs.models` — keep it there).
  `RawRecord(endpoint, external_id, body, occurred_at=None)` is what receivers
  and collectors build.

- `backend/vcs/providers/convert.py:47-73` — `pull_request()` builds
  `defaults` with `state`, `opened_at`, `merged_at`, `closed_at`, ... and
  `commit_shas` only `if record.commit_shas:`, then
  `PullRequest.objects.update_or_create(repository=..., number=..., defaults=defaults)`.

- Receivers (all three: verify → `staging.store(...)` → `_enqueue(stored.pk)` → 202):
  - `backend/vcs/webhooks/github.py` — `SIGNATURE_HEADER = "HTTP_X_HUB_SIGNATURE_256"`,
    `EVENT_HEADER = "HTTP_X_GITHUB_EVENT"`; `_record()` sets
    `occurred_at=github.parse_timestamp(pull_request.get("updated_at"))`.
    The delivery id header GitHub sends is `X-GitHub-Delivery`
    (`request.META["HTTP_X_GITHUB_DELIVERY"]`); not read today.
  - `backend/vcs/webhooks/gitlab.py` — `TOKEN_HEADER = "HTTP_X_GITLAB_TOKEN"`,
    `EVENT_HEADER = "HTTP_X_GITLAB_EVENT"`; `occurred_at=gitlab.parse_timestamp(attributes.get("updated_at"))`.
    GitLab sends `X-Gitlab-Event-UUID` (`HTTP_X_GITLAB_EVENT_UUID`); not read.
  - `backend/vcs/webhooks/bitbucket.py` — `SIGNATURE_HEADER = "HTTP_X_HUB_SIGNATURE"`,
    `EVENT_HEADER = "HTTP_X_EVENT_KEY"`. Bitbucket sends `X-Request-UUID`
    (`HTTP_X_REQUEST_UUID`); not read.
- `backend/vcs/tasks.py:112-145` — `process(payload)` extracts and converts
  one `RawPayload`; `process_raw.delay(raw_id)` is what receivers enqueue.
- `backend/vcs/migrations/` — latest is `0003_pullrequest_external_id.py`; the
  new migration will be `0004_...`.
- Tests:
  - `backend/tests/test_staging.py` — `PR_BODY` (GitHub shape, `updated_at: "2026-02-02T10:00:00Z"`),
    `collected(installation, endpoint, body, when=...)` builds a `RawRecord`
    with `occurred_at=datetime.fromisoformat(when)`; `payload(installation)`
    and `post(client, body, *, secret=WEBHOOK_SECRET, event="pull_request")`
    drive `/api/v1/webhooks/github`. **`test_refetching_the_same_entity_updates_one_row`
    (line 109) asserts the current unconditional overwrite** — it stores the
    same `when` twice with a renamed title; after this plan an *equal*
    timestamp must still update (same instant is not "older"), so the test
    keeps passing as written; add the older-payload case beside it.
  - `backend/tests/test_gitlab_provider.py` — `hook_payload(action="open", **overrides)`,
    `post(client, payload, *, token=SECRET, event="Merge Request Hook")`
    (headers `HTTP_X_GITLAB_TOKEN`, `HTTP_X_GITLAB_EVENT`).
  - `backend/tests/test_bitbucket_provider.py` — `hook_payload(**overrides)`,
    `post(client, payload, *, secret=SECRET, event="pullrequest:created", sign=True)`
    (headers `HTTP_X_EVENT_KEY`, `HTTP_X_HUB_SIGNATURE`).
    `test_a_merge_event_is_handled` (line 276) is the closest lifecycle test.

Conventions: receivers answer 401 identically for unknown installation and bad
signature (an oracle otherwise) — keep that. Comments say why. Money and time
never move backwards silently.

## Commands you will need

| Purpose | Command | Expected on success |
|---|---|---|
| Services | `make up && make migrate` | exit 0 |
| Make migration | `cd backend && ../.venv/bin/python manage.py makemigrations vcs -n webhook_delivery` | one new file `backend/vcs/migrations/0004_webhook_delivery.py` |
| Migration check | `cd backend && ../.venv/bin/python manage.py makemigrations --check --dry-run` | `No changes detected` |
| These tests | `DATABASE_URL=postgres://tokenomics:tokenomics@localhost:5432/tokenomics_test REDIS_URL=redis://localhost:6379/1 CLICKHOUSE_HOST=localhost CLICKHOUSE_USER=tokenomics CLICKHOUSE_PASSWORD=tokenomics .venv/bin/pytest backend/tests/test_staging.py backend/tests/test_gitlab_provider.py backend/tests/test_bitbucket_provider.py -q` | all pass |
| Full suite | `make test` | all pass |
| Lint | `make lint` | `All checks passed!` |

## Scope

**In scope**:
- `backend/vcs/staging.py` — `store()`, plus a new `WebhookDelivery` model
- `backend/vcs/migrations/0004_webhook_delivery.py` (generated)
- `backend/vcs/webhooks/github.py`, `gitlab.py`, `bitbucket.py` — record the
  delivery id, short-circuit repeats
- `backend/tests/test_staging.py`, `backend/tests/test_gitlab_provider.py`,
  `backend/tests/test_bitbucket_provider.py` — new tests

**Out of scope**:
- `backend/vcs/providers/convert.py` — once the raw store is monotonic, convert
  is correct; do not add a second guard there.
- `backend/vcs/matching.py`, attribution windows — unchanged.
- The nightly REST sweep (`vcs/tasks.py` `collect_pull_requests`) — it goes
  through the same `store()`, so it inherits the guard.
- Signature verification code — correct today; do not restructure.

## Git workflow

- Branch: `advisor/007-webhooks-never-regress-pr-state`
- Commits per step, e.g. `fix(vcs): a raw payload is only replaced by a newer one`,
  `feat(vcs): acknowledge a repeated webhook delivery without reprocessing`,
  `test(vcs): pull request lifecycle across all three providers`
- No AI attribution trailers. Do not push unless instructed.

## Steps

### Step 1: Failing test — an older payload must not win

In `backend/tests/test_staging.py`, after
`test_refetching_the_same_entity_updates_one_row`, add:

```python
def test_an_older_payload_never_overwrites_a_newer_one(tenant, installation):
    """Providers do not guarantee delivery order, and GitHub redelivers on
    purpose. The window a PR is billed over ends at merged_at, so letting an
    old 'opened' body replace a 'merged' one moves money."""
    newer = collected(
        installation,
        github.ENDPOINT_PULL_REQUEST,
        {**PR_BODY, "state": "closed", "merged_at": "2026-02-03T10:00:00Z"},
        when="2026-02-03T10:00:00+00:00",
    )
    older = collected(installation, github.ENDPOINT_PULL_REQUEST, PR_BODY)  # 2026-02-02

    staging.store(tenant, newer, provider="github", connection_id=installation.pk)
    staging.store(tenant, older, provider="github", connection_id=installation.pk)

    row = RawPayload.objects.get()
    assert row.body["merged_at"] == "2026-02-03T10:00:00Z"
    assert row.occurred_at == datetime(2026, 2, 3, 10, 0, tzinfo=UTC)
```

**Verify**: test command → this test FAILS (`merged_at` is `None`).

### Step 2: Make `store()` monotonic in `occurred_at`

Replace the body of `store()` in `backend/vcs/staging.py`:

```python
    now = fetched_at or timezone.now()
    occurred_at = record.occurred_at or now

    with transaction.atomic():
        existing = (
            RawPayload.objects.select_for_update()
            .filter(
                tenant=tenant,
                provider=provider,
                connection_id=connection_id,
                endpoint=record.endpoint,
                external_id=record.external_id,
            )
            .first()
        )
        if existing is None:
            return RawPayload.objects.create(
                tenant=tenant,
                provider=provider,
                connection_id=connection_id,
                endpoint=record.endpoint,
                external_id=record.external_id,
                occurred_at=occurred_at,
                fetched_at=now,
                body=record.body,
            )
        # Providers do not guarantee delivery order and GitHub redelivers on
        # purpose. The stored body is the entity as of `occurred_at`; a payload
        # describing an earlier state must not replace a later one, or a
        # merged PR reopens and its attribution window runs to now(). Equal
        # timestamps still update: the same instant is a refetch, not a
        # regression. A payload with no timestamp of its own (`occurred_at`
        # falls back to now) is treated as current -- every provider module
        # sets it from the entity's updated_at, so that path is the exception.
        if occurred_at < existing.occurred_at:
            existing.fetched_at = now
            existing.save(update_fields=["fetched_at"])
            return existing
        existing.occurred_at = occurred_at
        existing.fetched_at = now
        existing.body = record.body
        existing.save(update_fields=["occurred_at", "fetched_at", "body"])
        return existing
```

Add `from django.db import models, transaction` (models is already imported).
Keep the docstring, extend it with one sentence: "Re-fetching the same entity
updates it in place, unless the re-fetch describes an older state."

**Verify**: test command → Step 1's test passes; `test_refetching_the_same_entity_updates_one_row`
still passes (equal timestamps update).

### Step 3: Delivery-id dedup — model and migration

In `backend/vcs/staging.py`, add beside `RawPayload`:

```python
class WebhookDelivery(models.Model):
    """One provider delivery id we have already accepted.

    A signature proves who sent a body, not that we have not seen it before.
    Every provider stamps a per-delivery id; remembering it turns a replayed or
    redelivered request into an acknowledgement instead of a second pass
    through the convert stage.
    """

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name="webhook_deliveries")
    provider = models.CharField(max_length=20)
    delivery_id = models.CharField(max_length=128)
    raw_payload = models.ForeignKey(
        RawPayload, null=True, blank=True, on_delete=models.SET_NULL, related_name="deliveries"
    )
    received_at = models.DateTimeField(default=timezone.now)

    class Meta:
        app_label = "vcs"
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "delivery_id"], name="vcs_webhookdelivery_unique"
            )
        ]
        indexes = [models.Index(fields=["tenant", "received_at"])]
```

Add a helper in the same module:

```python
def remember_delivery(tenant: Tenant, *, provider: str, delivery_id: str, raw_payload=None) -> bool:
    """Record a delivery id. False means we had already seen it."""
    if not delivery_id:
        # No id to remember: the provider (or a proxy) stripped it. Process the
        # body -- the occurred_at guard in store() still refuses a regression.
        return True
    try:
        with transaction.atomic():
            WebhookDelivery.objects.create(
                tenant=tenant, provider=provider, delivery_id=delivery_id[:128],
                raw_payload=raw_payload,
            )
    except IntegrityError:
        return False
    return True
```

(`from django.db import IntegrityError, models, transaction`.)

Generate the migration (command above). Open the generated file and confirm it
only creates `WebhookDelivery` with the constraint and index.

**Verify**: `makemigrations --check --dry-run` → `No changes detected`;
`make migrate` → applies `vcs.0004_webhook_delivery`.

### Step 4: Receivers record and short-circuit

In each receiver, after the installation/signature check succeeds and *before*
`staging.store(...)`, read the provider's delivery header and call
`remember_delivery`. Because `remember_delivery` needs a `raw_payload` to
link, the simplest correct order is: check-and-remember first with
`raw_payload=None`, then store, then (optional) set the FK. Keep it simple —
store the id first; the FK is informational:

`github.py` (`receive`, after the `record is None` check):

```python
    delivery_id = request.META.get("HTTP_X_GITHUB_DELIVERY", "")
    if not staging.remember_delivery(
        installation.tenant, provider=github.PROVIDER, delivery_id=delivery_id
    ):
        # Already accepted this exact delivery: acknowledge so the provider
        # stops retrying, and do nothing -- a second pass is a replay.
        return JsonResponse({"status": "duplicate", "delivery_id": delivery_id}, status=202)
```

`gitlab.py`: header `HTTP_X_GITLAB_EVENT_UUID`, provider `gitlab.PROVIDER`.
`bitbucket.py`: header `HTTP_X_REQUEST_UUID`, provider `bitbucket.PROVIDER`.

Do this only after authentication succeeded, so an unauthenticated caller
cannot burn a legitimate delivery id.

**Verify**: existing receiver tests still pass (they send no delivery header →
`remember_delivery` returns True → unchanged behaviour).

### Step 5: Receiver tests — a repeat is acknowledged, not reprocessed

`backend/tests/test_staging.py` (GitHub): extend `post()` to accept
`delivery_id: str | None = None` and set `headers["HTTP_X_GITHUB_DELIVERY"]`
when given. Add:

```python
def test_a_redelivered_webhook_is_acknowledged_once(client, installation, repository, monkeypatch):
    calls = []
    monkeypatch.setattr("vcs.webhooks.github._enqueue", lambda raw_id: calls.append(raw_id))

    first = post(client, payload(installation), delivery_id="d-1")
    second = post(client, payload(installation), delivery_id="d-1")

    assert first.status_code == second.status_code == 202
    assert second.json()["status"] == "duplicate"
    assert len(calls) == 1
    assert RawPayload.objects.count() == 1
```

Mirror the same test in `test_gitlab_provider.py` (header
`HTTP_X_GITLAB_EVENT_UUID`, patch `vcs.webhooks.gitlab._enqueue`) and
`test_bitbucket_provider.py` (`HTTP_X_REQUEST_UUID`, `vcs.webhooks.bitbucket._enqueue`).
Read each file's `post()` helper first and add the header the same way its
other headers are added.

**Verify**: test command → the three new tests pass.

### Step 6: Lifecycle tests — open → merge → older replay → reopen

In `backend/tests/test_staging.py`, add one end-to-end test that drives the
receiver, then `tasks.process()` (see `staged`/`test_replay_converts_raw_into_domain_rows`
for how `process` is invoked on a `RawPayload`), and asserts the `PullRequest`
row after each transition:

```python
def test_out_of_order_deliveries_never_move_a_pr_backwards(client, installation, repository, monkeypatch):
    monkeypatch.setattr("vcs.webhooks.github._enqueue", lambda raw_id: None)

    def deliver(body, delivery_id):
        assert post(client, {**payload(installation), "pull_request": body}, delivery_id=delivery_id).status_code == 202
        for raw in RawPayload.objects.all():
            tasks.process(raw)
        return PullRequest.objects.get(repository=repository, number=7)

    opened = deliver(PR_BODY, "d-open")
    assert opened.state == PullRequest.State.OPEN

    merged = deliver(
        {**PR_BODY, "state": "closed", "merged_at": "2026-02-03T10:00:00Z",
         "closed_at": "2026-02-03T10:00:00Z", "updated_at": "2026-02-03T10:00:00Z"},
        "d-merge",
    )
    assert merged.state == PullRequest.State.MERGED
    assert merged.merged_at == datetime(2026, 2, 3, 10, 0, tzinfo=UTC)

    # A late redelivery of the *original* opened body, with its original updated_at.
    replayed = deliver(PR_BODY, "d-open-late")
    assert replayed.state == PullRequest.State.MERGED
    assert replayed.merged_at == datetime(2026, 2, 3, 10, 0, tzinfo=UTC)

    # A genuine reopen carries a newer updated_at and does move the row.
    reopened = deliver(
        {**PR_BODY, "state": "open", "merged_at": None, "closed_at": None,
         "updated_at": "2026-02-04T10:00:00Z"},
        "d-reopen",
    )
    assert reopened.state == PullRequest.State.OPEN
    assert reopened.merged_at is None
```

Check how `github.extract_pull_request` maps `state`/`merged_at` to
`PullRequest.State.MERGED` (read `backend/vcs/providers/github.py`) and adjust
the body fields to whatever it reads (it may need `"merged": True`).

**Verify**: test command → passes. If the "reopen" step fails because convert
does not clear `merged_at`, that is a real, separate defect — STOP and report;
do not patch convert here.

### Step 7: Lint, migrations check, full suite

**Verify**: `make lint` → `All checks passed!`; `makemigrations --check --dry-run` →
`No changes detected`; `make test` → all pass.

## Test plan

- Storage: older payload never overwrites; equal timestamp still updates
  (existing test).
- Receivers ×3: repeated delivery id → 202 `duplicate`, one `RawPayload`, one
  enqueue.
- Lifecycle: open → merge → late replay of open → reopen, asserting `state`
  and `merged_at` after each.
- Pattern: `backend/tests/test_staging.py` (fixtures `tenant`, `installation`,
  `repository`, `collected`, `payload`, `post`).

## Done criteria

- [ ] `make lint` exits 0; `make test` exits 0
- [ ] `backend/vcs/migrations/0004_webhook_delivery.py` exists; `makemigrations --check` clean
- [ ] `grep -n "HTTP_X_GITHUB_DELIVERY" backend/vcs/webhooks/github.py`, `grep -n "HTTP_X_GITLAB_EVENT_UUID" backend/vcs/webhooks/gitlab.py`, `grep -n "HTTP_X_REQUEST_UUID" backend/vcs/webhooks/bitbucket.py` each match
- [ ] `grep -n "occurred_at < existing.occurred_at" backend/vcs/staging.py` matches
- [ ] No files outside the in-scope list are modified
- [ ] `plans/README.md` status row updated

## STOP conditions

Stop and report back if:

- `store()` or any receiver no longer matches the excerpts.
- `RawPayload` is not the model referenced by `vcs_rawpayload_unique` (schema drift).
- The lifecycle test's reopen step fails because `convert.pull_request` keeps
  `merged_at` — report as a separate finding.
- `makemigrations` generates changes outside `vcs` or more than one file.
- A provider module's `parse_timestamp` returns naive datetimes (the comparison
  in Step 2 would raise) — report which.

## Maintenance notes

- `WebhookDelivery` grows by one row per accepted delivery. Add it to
  `tenants/retention.py`'s Postgres retention when that lands (the module
  notes Postgres-side retention "is not built"); until then it is small.
- The 128-char cap on `delivery_id` truncates; all three providers use UUIDs.
- Reviewer: confirm no receiver calls `remember_delivery` before the signature
  check, and that the duplicate response is 202 (a 4xx would make GitHub
  retry forever).
- Deferred: a freshness window (reject deliveries older than N days) was
  considered and rejected — GitHub redelivers legitimately and the monotonic
  `occurred_at` guard already makes a stale replay a no-op.
