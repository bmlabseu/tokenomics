"""GitLab, in the same three stages as every other provider.

GitLab calls it a merge request; the domain calls it a pull request, and so do
the endpoint constants here. That is deliberate: the endpoint names the concept
the pipeline handles, not the vendor's word for it, so `vcs.tasks.process`
dispatches on one set of names for every provider and the raw table's
`(provider, endpoint, external_id)` key keeps the two apart anyway. A
`ENDPOINT_MERGE_REQUEST` would have bought nothing but a branch in the
convertor.

Three differences from GitHub worth knowing, because each one is a place a
plausible-looking implementation is quietly wrong:

**Numbers.** A merge request has both an `id` (globally unique) and an `iid`
(per project, and the number a human sees in the URL). `PullRequest.number` is
the human's number, so it is `iid` everywhere. Using `id` would produce rows
whose numbers match no link anyone can follow, and would silently break the
`(repository, number)` uniqueness the convertor relies on.

**Line counts.** GitLab does not return additions/deletions on the merge
request object at all. They arrive only from a separate changes endpoint, and
`PullRequestRecord` defaults them to zero -- which is honest, since zero here
means "not collected" the same way it does when GitHub omits them on a list
response. `ai_file_share` already reports `changed_files: None` as approximate
rather than as a measured zero.

**Commit authorship.** GitLab's commit payload carries `author_email` and
`author_name` and no resolved account, so the VCS-commit-pair rung -- the
strongest one the ladder has -- gets nothing from GitLab. `extract_commit_pairs`
returns an empty list rather than pairing an email with itself, which would
manufacture evidence the provider never gave us.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import datetime
from urllib.parse import quote

import httpx
from django.utils import timezone

from connectors import retry
from connectors.ratelimit import acquire
from identity.didgen import domain_id
from vcs.matching import normalize_repo_key
from vcs.providers.base import CommitAuthorPair, PullRequestRecord
from vcs.staging import RawRecord

PROVIDER = "gitlab"
API_ROOT = "https://gitlab.com/api/v4"

# GitLab.com allows 2000 authenticated requests/minute per user. Paced well
# under it: with raw staging a collector only runs on a first fetch, so there is
# nothing to gain from crowding the limit and a self-hosted instance may be far
# smaller than gitlab.com.
RATE_PER_SECOND = 10.0
BURST = 20

PAGE_SIZE = 100

# The concept, not the vendor's word for it -- see the module docstring.
ENDPOINT_PULL_REQUEST = "pull_request"
ENDPOINT_PULL_COMMITS = "pull_request_commits"


class GitLabClient:
    """Thin REST client. Paced on the way out, retried on 429 and 5xx.

    `api_root` is a parameter because self-hosted GitLab is the common case for
    the customers most likely to ask for this, and hardcoding gitlab.com would
    make the provider useless to them.
    """

    def __init__(
        self,
        token: str,
        *,
        connection_id: int = 0,
        api_root: str = API_ROOT,
        http: httpx.Client | None = None,
    ):
        self.token = token
        self.connection_id = connection_id
        self.api_root = api_root.rstrip("/")
        self._http = http or httpx.Client(timeout=30.0)

    @property
    def headers(self) -> dict[str, str]:
        # A personal or group access token. GitLab also accepts PRIVATE-TOKEN;
        # Bearer works for both that and OAuth, so there is one code path.
        return {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}

    def get(self, path: str, **params) -> httpx.Response:
        acquire(f"gitlab:{self.connection_id}", rate_per_second=RATE_PER_SECOND, burst=BURST)
        url = path if path.startswith("http") else f"{self.api_root}{path}"
        return retry.get(self._http, url, params=params, headers=self.headers)

    def post(self, path: str, json: dict) -> httpx.Response:
        acquire(f"gitlab:{self.connection_id}", rate_per_second=RATE_PER_SECOND, burst=BURST)
        url = path if path.startswith("http") else f"{self.api_root}{path}"
        response = self._http.post(url, json=json, headers=self.headers)
        response.raise_for_status()
        return response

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


# ---------------------------------------------------------------------------
# Collect -- the only network in this module
# ---------------------------------------------------------------------------


def collect_pull_requests(
    client: GitLabClient, repo_key: str, *, state: str = "all", since: datetime | None = None
) -> Iterator[RawRecord]:
    project = project_path(repo_key)
    params = {"order_by": "updated_at", "sort": "desc"}
    if state != "all":
        params["state"] = state
    if since:
        # Asking the server narrows the scan instead of paging to the cutoff.
        params["updated_after"] = since.isoformat()

    for body in client.paginate(f"/projects/{project}/merge_requests", **params):
        updated = parse_timestamp(body.get("updated_at"))
        if since and updated and updated < since:
            return
        yield RawRecord(
            endpoint=ENDPOINT_PULL_REQUEST,
            external_id=pull_request_id(client.connection_id, repo_key, body["iid"]),
            body=body,
            occurred_at=updated,
        )


def collect_pull_request_commits(
    client: GitLabClient, repo_key: str, number: int, *, occurred_at: datetime | None = None
) -> Iterator[RawRecord]:
    project = project_path(repo_key)
    commits = list(client.paginate(f"/projects/{project}/merge_requests/{number}/commits"))
    yield RawRecord(
        endpoint=ENDPOINT_PULL_COMMITS,
        external_id=pull_request_id(client.connection_id, repo_key, number),
        body=commits,
        occurred_at=occurred_at or timezone.now(),
    )


def list_repositories(client: GitLabClient, external_id: str) -> Iterator[tuple[str, str, str]]:
    """Every project the token's user is a member of, at Developer access or
    above -- the minimum that can create a repository-scoped webhook.

    `membership=true` rather than every public project on the instance: a
    personal access token can read far more than the org actually owns, and
    scoping to membership is the same boundary `docs/repository-scope.md`
    already draws for `Repository` rows.
    """
    for body in client.paginate("/projects", membership="true", min_access_level=30):
        url = body.get("web_url") or ""
        key = normalize_repo_key(url) if url else None
        if key:
            yield key, body.get("default_branch") or "main", str(body.get("id") or "")


def register_webhook(client: GitLabClient, project_id: str, webhook_url: str, secret: str) -> bool:
    """Register our webhook on this project, unless it is already there.

    Idempotent by listing first: `discover_repositories` runs on every sweep,
    and creating a duplicate hook on every run would double-post every merge
    request event from the second run onwards.
    """
    for hook in client.paginate(f"/projects/{project_id}/hooks"):
        if hook.get("url") == webhook_url:
            return False
    client.post(
        f"/projects/{project_id}/hooks",
        json={"url": webhook_url, "token": secret, "merge_requests_events": True},
    )
    return True


# ---------------------------------------------------------------------------
# Extract -- pure, reads a stored body
# ---------------------------------------------------------------------------

# GitLab reports `merged`, `opened`, `closed` and `locked`. The domain knows
# three states, and a locked merge request is still open to everyone but the
# people who can no longer comment on it.
_STATE = {"merged": "merged", "opened": "open", "locked": "open", "closed": "closed"}


def extract_pull_request(body: dict, *, marker: str = "") -> PullRequestRecord:
    author = body.get("author") or {}
    merged_at = parse_timestamp(body.get("merged_at"))
    state = _STATE.get(body.get("state") or "", "open")
    # A merge request can carry state "closed" and a merged_at, when it was
    # merged and the close event landed after. Merged wins: it is the fact that
    # decides whether the work reached the base branch.
    if merged_at:
        state = "merged"

    return PullRequestRecord(
        # The global id, not the iid. This is the proof-of-existence field and
        # `is_verified` gates attribution on it, so it wants the identifier
        # that is unique across the instance rather than within one project.
        external_id=str(body.get("id") or ""),
        # The iid, not the id -- see the module docstring.
        number=int(body["iid"]),
        title=body.get("title") or "",
        state=state,
        head_branch=body.get("source_branch") or "",
        base_branch=body.get("target_branch") or "",
        opened_at=parse_timestamp(body.get("created_at")) or timezone.now(),
        merged_at=merged_at,
        closed_at=parse_timestamp(body.get("closed_at")),
        author_login=(author.get("username") or "").strip().lower(),
        has_ai_marker=bool(marker) and marker.lower() in (body.get("description") or "").lower(),
    )


def extract_commit_pairs(body: list) -> list[CommitAuthorPair]:
    """Always empty, and deliberately so.

    The pair rung is strong precisely because GitHub resolves a git email to an
    account using verified addresses we cannot see. GitLab's commit payload
    carries the email the committer typed and no resolved account, so there is
    no second party to the pair. Returning `(email, email)` would look like
    evidence and be a restatement of the input.
    """
    return []


def extract_commit_shas(body: list) -> list[str]:
    return [entry["id"] for entry in body or [] if entry.get("id")]


# ---------------------------------------------------------------------------
# Convert -- writes domain rows, still no network
# ---------------------------------------------------------------------------


def convert_pull_request(repository, record: PullRequestRecord):
    from vcs.providers import convert

    return convert.pull_request(repository, record, provider=PROVIDER)


def convert_commit_pairs(tenant, pairs, *, connection_id: int = 0) -> int:
    from vcs.providers import convert

    return convert.commit_pairs(tenant, pairs, provider=PROVIDER, connection_id=connection_id)


# ---------------------------------------------------------------------------


def client_for(token: str, *, connection_id: int = 0, base_url: str = API_ROOT) -> GitLabClient:
    """The registry's uniform way to build this provider's client.

    `base_url` defaults to gitlab.com's API root; a self-managed instance
    passes its own, threaded through from the installation's stored OAuth
    credentials (`vcs.tasks._gitlab_client_for_installation`).
    """
    return GitLabClient(token, connection_id=connection_id, api_root=base_url)


def pull_request_number(body: dict) -> int:
    """The iid, not the id -- see the module docstring."""
    return int(body["iid"])


def pull_request_id(connection_id: int, repo_key: str, number: int) -> str:
    return domain_id(PROVIDER, "GitlabMergeRequest", connection_id, repo_key, number)


def project_path(repo_key: str) -> str:
    """`gitlab.com/acme/team/app` -> the URL-encoded `acme/team/app`.

    GitLab groups nest arbitrarily, so everything after the host is the project
    path -- unlike GitHub, where it is always exactly owner/name. Encoded whole
    because the API takes the path as a single segment.
    """
    parts = repo_key.split("/")
    if len(parts) < 3:
        raise ValueError(f"not a host/namespace/name repo key: {repo_key}")
    return quote("/".join(parts[1:]), safe="")


_ISO_Z = re.compile(r"Z$")


def parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(_ISO_Z.sub("+00:00", value))
