"""GitHub: collect raw, extract records, convert to domain rows.

The collectors are the only functions here that touch the network. Everything
below them reads a stored body, so a backfill or a restatement replays without
a single API call.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from datetime import datetime

import httpx
from django.utils import timezone

from connectors import retry
from connectors.ratelimit import acquire
from identity import api as identity
from identity.didgen import domain_id
from identity.models import Method as IdentityMethod
from vcs.matching import normalize_repo_key
from vcs.providers.base import CommitAuthorPair, ExternalIdentity, PullRequestRecord
from vcs.staging import RawRecord

logger = logging.getLogger(__name__)

PROVIDER = "github"
API_ROOT = "https://api.github.com"

# 5000 requests/hour on an installation token. Paced, not queued: with raw
# staging a collector only ever runs on a first fetch.
RATE_PER_SECOND = 5000 / 3600
BURST = 20

PAGE_SIZE = 100

ENDPOINT_PULL_REQUEST = "pull_request"
ENDPOINT_PULL_COMMITS = "pull_request_commits"
ENDPOINT_SAML_IDENTITIES = "saml_identities"

# One GraphQL call for the whole org. Authoritative, and readable with
# `members: read` -- no per-developer effort anywhere.
SAML_QUERY = """
query($login: String!, $cursor: String) {
  organization(login: $login) {
    samlIdentityProvider {
      externalIdentities(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          samlIdentity { nameId }
          user { login name }
        }
      }
    }
  }
}
"""


class GitHubClient:
    """Thin REST/GraphQL client. Paced on the way out, retried on 429 and 5xx."""

    def __init__(self, token: str, *, connection_id: int = 0, http: httpx.Client | None = None):
        self.token = token
        self.connection_id = connection_id
        self._http = http or httpx.Client(timeout=30.0)

    @property
    def headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def get(self, path: str, **params) -> httpx.Response:
        acquire(f"github:{self.connection_id}", rate_per_second=RATE_PER_SECOND, burst=BURST)
        url = path if path.startswith("http") else f"{API_ROOT}{path}"
        return retry.get(self._http, url, params=params, headers=self.headers)

    def paginate(self, path: str, **params) -> Iterator[dict]:
        page = 1
        while True:
            response = self.get(path, per_page=PAGE_SIZE, page=page, **params)
            batch = response.json()
            if not batch:
                return
            yield from batch
            if len(batch) < PAGE_SIZE:
                return
            page += 1

    def graphql(self, query: str, **variables) -> dict:
        acquire(f"github:{self.connection_id}", rate_per_second=RATE_PER_SECOND, burst=BURST)
        response = self._http.post(
            f"{API_ROOT}/graphql",
            json={"query": query, "variables": variables},
            headers=self.headers,
        )
        response.raise_for_status()
        return response.json()


# ---------------------------------------------------------------------------
# Collect -- the only network in this module
# ---------------------------------------------------------------------------


def collect_pull_requests(
    client: GitHubClient, repo_key: str, *, state: str = "all", since: datetime | None = None
) -> Iterator[RawRecord]:
    owner_repo = _owner_repo(repo_key)
    for body in client.paginate(
        f"/repos/{owner_repo}/pulls", state=state, sort="updated", direction="desc"
    ):
        updated = _dt(body.get("updated_at"))
        if since and updated and updated < since:
            return
        yield RawRecord(
            endpoint=ENDPOINT_PULL_REQUEST,
            external_id=pull_request_id(client.connection_id, repo_key, body["number"]),
            body=body,
            occurred_at=updated,
        )


def collect_pull_request_commits(
    client: GitHubClient, repo_key: str, number: int, *, occurred_at: datetime | None = None
) -> Iterator[RawRecord]:
    owner_repo = _owner_repo(repo_key)
    commits = list(client.paginate(f"/repos/{owner_repo}/pulls/{number}/commits"))
    yield RawRecord(
        endpoint=ENDPOINT_PULL_COMMITS,
        external_id=pull_request_id(client.connection_id, repo_key, number),
        body=commits,
        occurred_at=occurred_at or timezone.now(),
    )


def list_repositories(client: GitHubClient, external_id: str) -> Iterator[tuple[str, str, str]]:
    """Every repository the installation can see.

    `GET /installation/repositories` is its own paginated shape -- an envelope
    with a `repositories` array, not the bare list `client.paginate` assumes
    everywhere else in this module -- so it is walked by hand rather than
    forced through that helper.
    """
    page = 1
    while True:
        response = client.get("/installation/repositories", per_page=PAGE_SIZE, page=page)
        body = response.json()
        repositories = body.get("repositories") or []
        for repo in repositories:
            url = repo.get("html_url") or repo.get("clone_url") or ""
            key = normalize_repo_key(url) if url else None
            if key:
                yield key, repo.get("default_branch") or "main", str(repo.get("id") or "")
        if len(repositories) < PAGE_SIZE:
            return
        page += 1


def collect_saml_identities(client: GitHubClient, org_login: str) -> Iterator[RawRecord]:
    cursor = None
    nodes: list[dict] = []
    while True:
        payload = client.graphql(SAML_QUERY, login=org_login, cursor=cursor)
        provider = (payload.get("data") or {}).get("organization", {}).get("samlIdentityProvider")
        if not provider:
            break
        page = provider["externalIdentities"]
        nodes.extend(page.get("nodes") or [])
        if not page["pageInfo"]["hasNextPage"]:
            break
        cursor = page["pageInfo"]["endCursor"]

    yield RawRecord(
        endpoint=ENDPOINT_SAML_IDENTITIES,
        external_id=domain_id(PROVIDER, "SamlIdentities", client.connection_id, org_login),
        body=nodes,
        occurred_at=timezone.now(),
    )


# ---------------------------------------------------------------------------
# Extract -- pure, reads a stored body
# ---------------------------------------------------------------------------


def extract_pull_request(body: dict, *, marker: str = "") -> PullRequestRecord:
    head = body.get("head") or {}
    base = body.get("base") or {}
    user = body.get("user") or {}
    merged_at = _dt(body.get("merged_at"))
    return PullRequestRecord(
        external_id=str(body.get("node_id") or body.get("id") or ""),
        number=int(body["number"]),
        title=body.get("title") or "",
        state="merged" if merged_at else (body.get("state") or "open"),
        head_branch=head.get("ref") or "",
        base_branch=base.get("ref") or "",
        opened_at=_dt(body.get("created_at")) or timezone.now(),
        merged_at=merged_at,
        closed_at=_dt(body.get("closed_at")),
        additions=int(body.get("additions") or 0),
        deletions=int(body.get("deletions") or 0),
        changed_files=int(body.get("changed_files") or 0),
        author_login=user.get("login") or "",
        has_ai_marker=bool(marker) and marker.lower() in (body.get("body") or "").lower(),
    )


def extract_commit_pairs(body: list) -> list[CommitAuthorPair]:
    """Harvest every (git email, resolved login) pair the payload carries."""
    pairs: dict[tuple[str, str], CommitAuthorPair] = {}
    for entry in body or []:
        commit_author = ((entry.get("commit") or {}).get("author")) or {}
        resolved = entry.get("author") or {}
        email = (commit_author.get("email") or "").strip().lower()
        login = (resolved.get("login") or "").strip().lower()
        if not email or not login:
            continue
        pairs.setdefault(
            (email, login),
            CommitAuthorPair(
                email=email,
                login=login,
                full_name=commit_author.get("name") or "",
                api_type=resolved.get("type") or "",
                sha=entry.get("sha") or "",
            ),
        )
    return list(pairs.values())


def extract_commit_shas(body: list) -> list[str]:
    return [entry["sha"] for entry in body or [] if entry.get("sha")]


def extract_saml_identities(body: list) -> list[ExternalIdentity]:
    out = []
    for node in body or []:
        name_id = ((node.get("samlIdentity") or {}).get("nameId") or "").strip()
        user = node.get("user") or {}
        login = (user.get("login") or "").strip()
        if name_id and login:
            out.append(
                ExternalIdentity(name_id=name_id, login=login, full_name=user.get("name") or "")
            )
    return out


# ---------------------------------------------------------------------------
# Convert -- writes domain rows, still no network
# ---------------------------------------------------------------------------


def convert_pull_request(repository, record: PullRequestRecord):
    from vcs.providers import convert

    return convert.pull_request(repository, record, provider=PROVIDER)


def convert_commit_pairs(tenant, pairs, *, connection_id: int = 0) -> int:
    from vcs.providers import convert

    return convert.commit_pairs(tenant, pairs, provider=PROVIDER, connection_id=connection_id)


def convert_saml_identities(tenant, identities, *, connection_id: int = 0) -> int:
    placed = 0
    for entry in identities:
        # A nameId that is not an address is an opaque IdP subject; it pairs
        # with nothing else we hold, so there is nothing to resolve against.
        if "@" not in entry.name_id:
            continue
        user = identity.record_pair(
            tenant,
            email=entry.name_id,
            login=entry.login,
            method=IdentityMethod.SAML_EXTERNAL,
            source=PROVIDER,
            connection_id=connection_id,
            full_name=entry.full_name,
        )
        placed += user is not None
    return placed


# ---------------------------------------------------------------------------


def client_for(token: str, *, connection_id: int = 0) -> GitHubClient:
    """The registry's uniform way to build this provider's client."""
    return GitHubClient(token, connection_id=connection_id)


def pull_request_number(body: dict) -> int:
    """The number a human sees, which is the one `PullRequest.number` holds."""
    return int(body["number"])


def pull_request_id(connection_id: int, repo_key: str, number: int) -> str:
    return domain_id(PROVIDER, "GithubPullRequest", connection_id, repo_key, number)


def _owner_repo(repo_key: str) -> str:
    parts = repo_key.split("/")
    if len(parts) < 3:
        raise ValueError(f"not a host/owner/name repo key: {repo_key}")
    return "/".join(parts[-2:])


_ISO_Z = re.compile(r"Z$")


def parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(_ISO_Z.sub("+00:00", value))


_dt = parse_timestamp
