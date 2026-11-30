"""VCS pipeline tasks: collect raw, extract + convert, replay, mirror.

Collection is the only stage that touches a provider. Everything downstream
reads `vcs.staging.RawPayload`, so a backfill or a restatement over any window
runs with the network unplugged.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from celery import shared_task
from django.conf import settings
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from analytics.ch import write_client
from tenants.models import Tenant
from vcs import providers, scoping, staging
from vcs.models import (
    Installation,
    PullRequest,
    Repository,
    SessionPRLink,
    SessionPRLinkRetraction,
)

logger = logging.getLogger(__name__)

# link_pull_request deletes and recreates a PR's links, so created_at is the
# effective change stamp -- and now also records a SessionPRLinkRetraction for
# every session it drops, so the same lookback picks up tombstones to mirror.
MIRROR_LOOKBACK = timedelta(hours=1)

# Wide enough to catch a session that arrives days after a PR merged.
RELINK_WINDOW_DAYS = 21
SWEEP_LOOKBACK_DAYS = 90

BATCH = 5_000

COLUMNS = [
    "tenant_id",
    "session_id",
    "pr_number",
    "repo_key",
    "method",
    "confidence",
    "window_start",
    "window_end",
    "updated_at",
]


# ---------------------------------------------------------------------------
# Collect
# ---------------------------------------------------------------------------


@shared_task(name="vcs.tasks.collect_pull_requests")
def collect_pull_requests(repository_id: int, since_iso: str | None = None) -> int:
    """Fetch PRs and their commits into raw staging. Writes no domain rows."""
    repository = Repository.objects.select_related("tenant", "installation").get(pk=repository_id)
    module = _provider_for(repository)
    client = _client(repository)
    since = datetime.fromisoformat(since_iso) if since_iso else None

    stored = 0
    for record in module.collect_pull_requests(client, repository.repo_key, since=since):
        staging.store(
            repository.tenant,
            record,
            provider=module.PROVIDER,
            connection_id=client.connection_id,
        )
        stored += 1
        # The number a human sees, which is what the commits endpoint takes and
        # what `PullRequest.number` holds. GitLab calls it `iid`.
        number = module.pull_request_number(record.body)
        for commits in module.collect_pull_request_commits(
            client, repository.repo_key, number, occurred_at=record.occurred_at
        ):
            staging.store(
                repository.tenant,
                commits,
                provider=module.PROVIDER,
                connection_id=client.connection_id,
            )
            stored += 1
    return stored


@shared_task(name="vcs.tasks.collect_saml_identities")
def collect_saml_identities(installation_id: int, org_login: str) -> int:
    installation = Installation.objects.select_related("tenant").get(pk=installation_id)
    # SAML external identities are a GitHub Enterprise Cloud surface. Refused
    # rather than attempted elsewhere: a GitLab client would answer 404 and the
    # task would report zero identities, which reads as "nobody is federated"
    # rather than as "we asked the wrong provider".
    if installation.provider != providers.github.PROVIDER:
        raise ValueError(f"SAML identities are a GitHub surface, not {installation.provider}")
    client = _client_for_installation(installation)
    stored = 0
    for record in providers.github.collect_saml_identities(client, org_login):
        staging.store(
            installation.tenant,
            record,
            provider=providers.github.PROVIDER,
            connection_id=installation.pk,
        )
        stored += 1
    return stored


# ---------------------------------------------------------------------------
# Extract + convert
# ---------------------------------------------------------------------------


def process(payload) -> bool:
    """Extract and convert one stored payload. No network.

    Dispatches on the payload's own provider rather than a fixed module: the
    raw row records which provider produced it, so a replay of a two-year-old
    payload reaches the same convertor it would have then.

    Endpoint names are the concept and not the vendor's word for it -- GitLab's
    merge requests arrive under `pull_request` -- so this branches once for
    every provider instead of once per provider.
    """
    module = providers.get(payload.provider)
    tenant = payload.tenant

    if payload.endpoint == module.ENDPOINT_PULL_REQUEST:
        repository = _repository_for(payload)
        if repository is None:
            # Not silent: a delivery for a repository we have not discovered
            # yet (an app installed on an org before its first sweep, or a
            # repo added to an existing installation) is common, not a bug --
            # but until now nothing said so, which is indistinguishable from
            # the payload being dropped by design. The row stays in staging
            # either way; `replay_unprocessed_payloads` re-runs `process()`
            # for it once `discover_repositories` creates the `Repository`.
            logger.warning(
                "No repository %s for tenant %s; delivery %s kept in staging for the next sweep",
                _parse_external_id(payload.external_id)[3][0],
                tenant.pk,
                payload.pk,
            )
            return False
        record = module.extract_pull_request(payload.body)
        commits = staging.RawPayload.objects.filter(
            tenant=tenant,
            provider=payload.provider,
            connection_id=payload.connection_id,
            endpoint=module.ENDPOINT_PULL_COMMITS,
            external_id=payload.external_id,
        ).first()
        if commits is not None:
            record = _with_shas(record, module.extract_commit_shas(commits.body))
        module.convert_pull_request(repository, record)
        return True

    if payload.endpoint == module.ENDPOINT_PULL_COMMITS:
        pairs = module.extract_commit_pairs(payload.body)
        module.convert_commit_pairs(tenant, pairs, connection_id=payload.connection_id)
        return True

    # SAML external identities are a GitHub Enterprise Cloud surface and have no
    # counterpart elsewhere, so this is asked of the module rather than assumed
    # of it. A provider that does not offer it simply never stores the endpoint.
    saml = getattr(module, "ENDPOINT_SAML_IDENTITIES", None)
    if saml is not None and payload.endpoint == saml:
        entries = module.extract_saml_identities(payload.body)
        module.convert_saml_identities(tenant, entries, connection_id=payload.connection_id)
        return True

    logger.warning("No convertor for endpoint %s on %s", payload.endpoint, payload.provider)
    return False


@shared_task(name="vcs.tasks.process_raw")
def process_raw(payload_id: int) -> bool:
    payload = staging.RawPayload.objects.select_related("tenant").get(pk=payload_id)
    return process(payload)


@shared_task(name="vcs.tasks.backfill_replay")
def backfill_replay(
    tenant_id: int,
    *,
    provider: str = "github",
    endpoint: str | None = None,
    start: str | None = None,
    end: str | None = None,
) -> int:
    """Re-run extract + convert over stored raw for a window. Never re-fetches.

    Commit payloads first: the pairing they carry is what gives a PR an author.
    """
    tenant = Tenant.objects.get(pk=tenant_id)
    window = {
        "provider": provider,
        "start": datetime.fromisoformat(start) if start else None,
        "end": datetime.fromisoformat(end) if end else None,
    }
    # Endpoint names are the concept, shared across providers, so this order
    # is the pipeline's and not GitHub's -- see `providers.REPLAY_ORDER`.
    order = [endpoint] if endpoint else list(providers.REPLAY_ORDER)
    return sum(
        1
        for stage in order
        for payload in staging.replay(tenant, endpoint=stage, **window)
        if process(payload)
    )


# ---------------------------------------------------------------------------
# Mirror
# ---------------------------------------------------------------------------


@shared_task(name="vcs.tasks.mirror_pr_links")
def mirror_pr_links(minutes: int | None = None, ch=None, database: str | None = None) -> int:
    # See ingest.tasks._insert's comment: a literal "tokenomics" default here once
    # silently coincided with settings and stops coinciding the moment a
    # deployment configures a different CLICKHOUSE_DATABASE.
    database = database or settings.CLICKHOUSE_DATABASE
    now = timezone.now()
    since = now - (timedelta(minutes=minutes) if minutes else MIRROR_LOOKBACK)

    links = (
        SessionPRLink.objects.filter(created_at__gte=since)
        .select_related("session", "pull_request", "pull_request__repository")
        .order_by("pk")
        .iterator(chunk_size=BATCH)
    )

    rows = [
        [
            str(link.tenant_id),
            link.session.session_id,
            link.pull_request.number,
            link.pull_request.repository.repo_key,
            link.method,
            link.confidence,
            link.window_start,
            link.window_end,
            now,
            0,
        ]
        for link in links
    ]

    # A retracted link has nothing to replace it in the insert-only mirror, so
    # every retraction in the same lookback becomes a tombstone row: same key,
    # deleted = 1, a newer updated_at.
    #
    # Excluding a retraction whose (session, PR) has since been relinked is not
    # an optimisation, it is required for correctness: both rows would
    # otherwise be written by this same call with the identical `now`, tying
    # on the ReplacingMergeTree version column, and a tie is resolved
    # arbitrarily -- sometimes keeping the tombstone over the live link that
    # is the actual current truth. Skip it: the live link is mirrored via the
    # normal path above and is what should win.
    retractions = (
        SessionPRLinkRetraction.objects.filter(retracted_at__gte=since)
        .filter(
            ~Exists(
                SessionPRLink.objects.filter(
                    session_id=OuterRef("session_id"),
                    pull_request_id=OuterRef("pull_request_id"),
                )
            )
        )
        .select_related("session", "pull_request", "pull_request__repository")
        .order_by("pk")
        .iterator(chunk_size=BATCH)
    )
    tombstones = [
        [
            str(r.tenant_id),
            r.session.session_id,
            r.pull_request.number,
            r.pull_request.repository.repo_key,
            "",
            0.0,
            r.retracted_at,
            r.retracted_at,
            now,
            1,
        ]
        for r in retractions
    ]
    rows = rows + tombstones
    if not rows:
        return 0

    ch = ch or write_client(database=database)
    for start in range(0, len(rows), BATCH):
        ch.insert(
            "session_pr_link",
            rows[start : start + BATCH],
            column_names=[*COLUMNS, "deleted"],
            database=database,
        )
    return len(rows)


# ---------------------------------------------------------------------------


def _with_shas(record, shas: list[str]):
    from dataclasses import replace

    return replace(record, commit_shas=tuple(shas))


def _repository_for(payload):
    _, _, _, pk = _parse_external_id(payload.external_id)
    return Repository.objects.filter(tenant=payload.tenant, repo_key=pk[0]).first()


def _parse_external_id(value: str):
    from identity.didgen import parse

    return parse(value)


def _client(repository: Repository):
    if repository.installation is None:
        raise ValueError(f"{repository.repo_key} has no installation to collect with")
    return _client_for_installation(repository.installation)


def _provider_for(repository: Repository):
    if repository.installation is None:
        raise ValueError(f"{repository.repo_key} has no installation to collect with")
    return providers.get(repository.installation.provider)


def _client_for_installation(installation: Installation):
    from connectors.secrets import decrypt

    # A GitHub App installation carries no per-row secret at all -- the
    # private key is app-global and lives only in settings (see
    # `vcs.github_app`'s module docstring and `.env.example`). The stored
    # `credentials_encrypted` for one of these is the literal string "app",
    # which exists only so the column is never empty; it is never decrypted
    # for a call. Gated on `GITHUB_APP_ID` rather than on the stored value so
    # a server with no App configured keeps working against the tests that
    # encrypt a real bearer token for `provider=github`.
    if installation.provider == Installation.Provider.GITHUB and settings.GITHUB_APP_ID:
        from vcs import github_app

        return github_app.client_for_installation(installation)

    if installation.provider == Installation.Provider.GITLAB:
        return _gitlab_client_for_installation(installation)

    return providers.get(installation.provider).client_for(
        decrypt(installation.credentials_encrypted), connection_id=installation.pk
    )


def _gitlab_client_for_installation(installation: Installation):
    """A manually-entered group/personal access token is just the bearer
    string GitLab has always taken here; an OAuth installation
    (`vcs.views.GitlabCallbackView`) stores a JSON blob carrying a self-managed
    `base_url` and an expiring token pair instead. Both have to keep working,
    because both are still how a GitLab installation gets created.
    """
    import json

    from connectors.secrets import decrypt, encrypt

    raw = decrypt(installation.credentials_encrypted)
    try:
        data = json.loads(raw)
    except ValueError:
        data = None

    if not isinstance(data, dict) or "access_token" not in data:
        return providers.gitlab.client_for(raw, connection_id=installation.pk)

    base_host = (data.get("base_url") or "https://gitlab.com").rstrip("/")
    expires_at = datetime.fromisoformat(data["expires_at"]) if data.get("expires_at") else None
    if expires_at is not None and expires_at - timezone.now() < timedelta(minutes=5):
        data = _refresh_gitlab_token(base_host, data)
        installation.credentials_encrypted = encrypt(json.dumps(data))
        installation.save(update_fields=["credentials_encrypted"])

    return providers.gitlab.client_for(
        data["access_token"], connection_id=installation.pk, base_url=f"{base_host}/api/v4"
    )


def _refresh_gitlab_token(base_host: str, data: dict) -> dict:
    import httpx

    response = httpx.post(
        f"{base_host}/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": data["refresh_token"],
            "client_id": settings.GITLAB_OAUTH_CLIENT_ID,
            "client_secret": settings.GITLAB_OAUTH_CLIENT_SECRET,
        },
    )
    response.raise_for_status()
    body = response.json()
    return {
        "base_url": data.get("base_url"),
        "access_token": body["access_token"],
        "refresh_token": body.get("refresh_token", data["refresh_token"]),
        "expires_at": (
            timezone.now() + timedelta(seconds=body.get("expires_in", 7200))
        ).isoformat(),
    }


@shared_task(name="vcs.tasks.relink_recent_pull_requests")
def relink_recent_pull_requests(days: int = RELINK_WINDOW_DAYS) -> int:
    """Re-run attribution over recently active PRs.

    Sessions arrive late from laptops that were asleep, so a PR's attribution is
    not final when its merge webhook lands. Without this task nothing ever calls
    link_pull_request outside tests, SessionPRLink stays empty, and agg_pr_daily
    reports nothing.
    """
    from attribution.periods import PeriodClosed
    from vcs.matching import link_pull_request

    since = timezone.now() - timedelta(days=days)
    queryset = (
        PullRequest.objects.filter(
            Q(merged_at__gte=since) | Q(closed_at__gte=since) | Q(opened_at__gte=since)
        )
        .select_related("repository", "tenant")
        .order_by("pk")
    )

    linked = 0
    for pr in queryset.iterator(chunk_size=200):
        try:
            linked += link_pull_request(pr)
        except PeriodClosed:
            # Signed off. A correction is a restatement, not a rewrite.
            continue
        except Exception:
            # One bad PR must not abort the sweep.
            logger.exception("Relink failed for PR %s#%s", pr.repository_id, pr.number)
    return linked


@shared_task(name="vcs.tasks.sweep_all_installations")
def sweep_all_installations(days: int = SWEEP_LOOKBACK_DAYS) -> int:
    """Nightly reconciliation. GitHub does not retry failed webhook deliveries,
    so this sweep, not delivery replay, is the actual safety net."""
    since = (timezone.now() - timedelta(days=days)).isoformat()

    queued = 0
    for repository_id in Repository.objects.values_list("pk", flat=True).iterator():
        collect_pull_requests.delay(repository_id, since)
        queued += 1
    return queued


# ---------------------------------------------------------------------------
# Discovery -- what makes "connect a VCS app" actually populate anything
# ---------------------------------------------------------------------------

# How far back the first backfill reaches for a repository this installation
# has never seen before. Wide enough to seed a useful dashboard on day one,
# narrow enough that connecting a five-year-old repository does not queue a
# collection job that walks its entire history.
DISCOVERY_BACKFILL_DAYS = 90


@shared_task(name="vcs.tasks.discover_repositories")
def discover_repositories(installation_id: int) -> int:
    """Create `Repository` rows for everything the installation can see,
    register webhooks where the provider needs one, then backfill.

    This is the task that makes "connect a code host" mean anything: nothing
    else in the product creates a `Repository` row outside a webhook that
    already has one to attach to, or the demo seed. Idempotent, so it is safe
    to call from the create endpoint, the callback, and the nightly sweep
    alike -- `update_or_create` on `(tenant, repo_key)` and a hook-listing
    check before every `register_webhook` mean re-running this finds nothing
    new to do rather than duplicating rows or hooks.
    """
    installation = Installation.objects.select_related("tenant").get(pk=installation_id)
    module = providers.get(installation.provider)
    client = _client_for_installation(installation)

    discovered = 0
    try:
        for repo_key, default_branch, provider_repo_id in module.list_repositories(
            client, installation.external_id
        ):
            repository, _ = Repository.objects.update_or_create(
                tenant=installation.tenant,
                repo_key=repo_key,
                defaults={"installation": installation, "default_branch": default_branch},
            )
            _register_webhook(module, client, installation, repository, provider_repo_id)
            collect_pull_requests.delay(
                repository.pk,
                (timezone.now() - timedelta(days=DISCOVERY_BACKFILL_DAYS)).isoformat(),
            )
            discovered += 1
    except Exception as exc:
        installation.last_error = str(exc)[:2000]
        installation.save(update_fields=["last_error"])
        raise
    else:
        installation.last_synced_at = timezone.now()
        installation.last_error = ""
        installation.save(update_fields=["last_synced_at", "last_error"])
        # A webhook can arrive for a repository between "the app was
        # installed" and "discovery ran" -- process() kept it in staging
        # rather than dropping it (BUG-05); this is what turns that wait into
        # forward progress instead of a payload that sits there forever.
        replay_unprocessed_payloads(installation.tenant_id, installation.provider)
    finally:
        # The ingest scope caches owned `host/owner` prefixes per tenant; a
        # newly connected installation is exactly the change that cache needs
        # to see, on the same request cycle `PolicyView.patch` invalidates it
        # for -- see `vcs.scoping`'s module docstring.
        scoping.invalidate(installation.tenant_id)

    return discovered


def _register_webhook(
    module, client, installation: Installation, repository: Repository, provider_repo_id: str
) -> None:
    """Register a per-repository webhook where the provider needs one.

    GitHub needs none: a single App-level webhook already covers every
    installation, configured once on the App itself (see `github_app`'s
    module docstring and the callback in `vcs.views`).
    """
    register = getattr(module, "register_webhook", None)
    if register is None:
        return

    from connectors.secrets import decrypt

    secret = decrypt(installation.webhook_secret_encrypted)
    webhook_url = f"{settings.PUBLIC_BASE_URL.rstrip('/')}/api/v1/webhooks/{installation.provider}"
    if installation.provider == Installation.Provider.GITLAB:
        register(client, provider_repo_id, webhook_url, secret)
    else:
        # Bitbucket addresses a repository by "workspace/repo-name", not by
        # the internal uuid `list_repositories` yields as `provider_repo_id`
        # -- see `workspace_repo`, which is exactly this reduction.
        register(client, module.workspace_repo(repository.repo_key), webhook_url, secret)


@shared_task(name="vcs.tasks.sweep_installations")
def sweep_installations() -> int:
    """Daily discovery sweep over every installation.

    `sweep_all_installations` above walks `Repository` rows, so it can only
    ever reconcile repositories this product already knows about -- it never
    reaches a repository added to an installation after the last discovery
    run, or an installation whose first discovery failed. This is the sweep
    that closes that gap, and the reason a delivery for an unseen repository
    (`process()`'s warning above) eventually resolves itself without an
    operator doing anything.
    """
    queued = 0
    for installation_id in Installation.objects.values_list("pk", flat=True).iterator():
        discover_repositories.delay(installation_id)
        queued += 1
    return queued


def replay_unprocessed_payloads(tenant_id: int, provider: str) -> int:
    """Re-run `process()` for staged pull-request payloads whose repository
    now exists.

    Called after `discover_repositories` creates `Repository` rows: a webhook
    that arrived before the repository was known was kept in staging rather
    than dropped (BUG-05), and this is what turns that wait into forward
    progress instead of a payload that sits there forever.
    """
    module = providers.get(provider)
    processed = 0
    for payload in staging.RawPayload.objects.filter(
        tenant_id=tenant_id, provider=provider, endpoint=module.ENDPOINT_PULL_REQUEST
    ).iterator(chunk_size=500):
        if _repository_for(payload) is not None and process(payload):
            processed += 1
    return processed
