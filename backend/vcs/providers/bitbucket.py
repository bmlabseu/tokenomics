"""Bitbucket Cloud, in the same three stages as every other provider.

Four differences from the other two, each somewhere a plausible-looking
implementation is quietly wrong:

**Pagination is an envelope.** GitHub and GitLab return a bare array and are
done when a short page arrives; Bitbucket returns `{values: [...], next: url}`
and the only reliable end condition is the absence of `next`. Counting page
lengths here would stop early on any page the server chose to trim.

**The number is `id`.** Bitbucket has no separate per-repository counter -- `id`
*is* the number in the URL. So unlike GitLab there is nothing to disambiguate,
and unlike GitHub the same field serves as the external id, which is why
`external_id` is qualified with the repo key: an `id` of 7 is not unique across
an instance the way a GitHub node id or a GitLab global id is.

**There is no merged timestamp.** The API reports `state: MERGED` and an
`updated_on`, and nothing that says when the merge happened. `updated_on` is
used and it is an upper bound, not the moment -- a merged pull request touched
again afterwards reports the later time. The attribution window derives from
this, so it errs towards a wider window rather than a wrong one, and the
docstring is the only place that fact is recorded.

**Commit authorship is sometimes resolvable.** Bitbucket returns the raw git
author string and, when it can match it to an account, a nested `user`. So the
commit-pair rung works here where it cannot on GitLab -- but only for the
commits it actually resolved, and `extract_commit_pairs` drops the rest rather
than pairing an address with itself.
"""

from __future__ import annotations

import base64
import re
from collections.abc import Iterator
from datetime import datetime

import httpx
from django.utils import timezone

from connectors import retry
from connectors.ratelimit import acquire
from identity.didgen import domain_id
from vcs.matching import normalize_repo_key
from vcs.providers.base import CommitAuthorPair, PullRequestRecord
from vcs.staging import RawRecord

PROVIDER = "bitbucket"
API_ROOT = "https://api.bitbucket.org/2.0"

# 1000 requests/hour for an app password on Bitbucket Cloud. Paced under it for
# the same reason as the others: with raw staging a collector only runs on a
# first fetch, so there is nothing to gain from crowding the limit.
RATE_PER_SECOND = 1000 / 3600
BURST = 10

PAGE_SIZE = 50

ENDPOINT_PULL_REQUEST = "pull_request"
ENDPOINT_PULL_COMMITS = "pull_request_commits"

# Bitbucket reports OPEN, MERGED, DECLINED and SUPERSEDED. The domain knows
# three states, and a superseded pull request is one that was replaced without
# landing -- closed, not merged.
_STATE = {"OPEN": "open", "MERGED": "merged", "DECLINED": "closed", "SUPERSEDED": "closed"}

# "Victor Brinkhorst <victor@acme.example>" -- the raw git author line.
_RAW_AUTHOR = re.compile(r"^(?P<name>.*?)\s*<(?P<email>[^>]+)>\s*$")


class BitbucketClient:
    """Thin REST client. Paced on the way out, retried on 429 and 5xx.

    Bitbucket Cloud's app passwords -- the only credential the connect form
    collects (see `vcs.views.InstallationListCreateView`) -- authenticate over
    HTTP Basic, not a bearer token, so `token` here is `"username:app_password"`
    whenever it carries a colon. A bare token with no colon still gets a
    Bearer header, which is what every existing test's throwaway credential
    (`b"app-password"`, no colon) exercises and keeps exercising unchanged.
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
        if ":" in self.token:
            username, _, app_password = self.token.partition(":")
            basic = base64.b64encode(f"{username}:{app_password}".encode()).decode()
            return {"Authorization": f"Basic {basic}", "Accept": "application/json"}
        return {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}

    def get(self, path: str, **params) -> httpx.Response:
        acquire(f"bitbucket:{self.connection_id}", rate_per_second=RATE_PER_SECOND, burst=BURST)
        url = path if path.startswith("http") else f"{self.api_root}{path}"
        return retry.get(self._http, url, params=params, headers=self.headers)

    def post(self, path: str, json: dict) -> httpx.Response:
        acquire(f"bitbucket:{self.connection_id}", rate_per_second=RATE_PER_SECOND, burst=BURST)
        url = path if path.startswith("http") else f"{self.api_root}{path}"
        response = self._http.post(url, json=json, headers=self.headers)
        response.raise_for_status()
        return response

    def paginate(self, path: str, **params) -> Iterator[dict]:
        """Follow `next` until it stops.

        Deliberately not "stop on a short page": Bitbucket may return fewer
        than `pagelen` and still have more, and the envelope tells us outright.
        """
        url, query = path, {"pagelen": PAGE_SIZE, **params}
        seen = 0
        while True:
            payload = self.get(url, **query).json()
            values = payload.get("values") or []
            yield from values
            seen += len(values)
            url = payload.get("next")
            if not url:
                return
            # `next` is a fully-qualified URL carrying its own paging state.
            query = {}
            # A server that keeps handing back a `next` forever would spin here
            # otherwise; nothing legitimate reaches this.
            if seen > 100_000:
                return


# ---------------------------------------------------------------------------
# Collect -- the only network in this module
# ---------------------------------------------------------------------------


def collect_pull_requests(
    client: BitbucketClient, repo_key: str, *, state: str = "all", since: datetime | None = None
) -> Iterator[RawRecord]:
    full_name = workspace_repo(repo_key)
    params = {"sort": "-updated_on"}
    if state != "all":
        params["state"] = state.upper()

    for body in client.paginate(f"/repositories/{full_name}/pullrequests", **params):
        updated = parse_timestamp(body.get("updated_on"))
        if since and updated and updated < since:
            return
        yield RawRecord(
            endpoint=ENDPOINT_PULL_REQUEST,
            external_id=pull_request_id(client.connection_id, repo_key, body["id"]),
            body=body,
            occurred_at=updated,
        )


def collect_pull_request_commits(
    client: BitbucketClient, repo_key: str, number: int, *, occurred_at: datetime | None = None
) -> Iterator[RawRecord]:
    full_name = workspace_repo(repo_key)
    commits = list(client.paginate(f"/repositories/{full_name}/pullrequests/{number}/commits"))
    yield RawRecord(
        endpoint=ENDPOINT_PULL_COMMITS,
        external_id=pull_request_id(client.connection_id, repo_key, number),
        body=commits,
        occurred_at=occurred_at or timezone.now(),
    )


def list_repositories(client: BitbucketClient, external_id: str) -> Iterator[tuple[str, str, str]]:
    """Every repository in the workspace the app password can see."""
    for body in client.paginate(f"/repositories/{external_id}", pagelen=PAGE_SIZE):
        url = ((body.get("links") or {}).get("html") or {}).get("href") or ""
        key = normalize_repo_key(url) if url else None
        if key:
            yield key, (body.get("mainbranch") or {}).get("name") or "main", body.get("uuid") or ""


def register_webhook(
    client: BitbucketClient, repo_full_name: str, webhook_url: str, secret: str
) -> bool:
    """Register our webhook on this repository, unless it is already there.

    Idempotent the same way `gitlab.register_webhook` is: `discover_repositories`
    runs on every sweep, and a duplicate hook would double-post every event
    from the second run onwards. Bitbucket Cloud has signed a hook's payload
    with a caller-supplied `secret` since 2023 -- the receiver
    (`vcs.webhooks.bitbucket`) refuses any delivery it cannot verify, so a hook
    created without one would be accepted by Bitbucket and rejected by us on
    every single delivery.
    """
    for hook in client.paginate(f"/repositories/{repo_full_name}/hooks"):
        if hook.get("url") == webhook_url:
            return False
    client.post(
        f"/repositories/{repo_full_name}/hooks",
        json={
            "description": "Tokenomics",
            "url": webhook_url,
            "active": True,
            "secret": secret,
            # Must match `vcs.webhooks.bitbucket.HANDLED_EVENTS` -- a hook
            # registered for fewer events than the receiver handles silently
            # never delivers the ones missing here.
            "events": [
                "pullrequest:created",
                "pullrequest:updated",
                "pullrequest:fulfilled",
                "pullrequest:rejected",
            ],
        },
    )
    return True


def probe_workspace(client: BitbucketClient, workspace_slug: str) -> bool:
    """Whether these credentials can read this workspace at all.

    Called before a Bitbucket installation is ever saved
    (`vcs.views.InstallationListCreateView`): a bad app password refused at
    entry with a 400 is a form the admin can fix in the next ten seconds,
    where the same failure discovered by the nightly sweep is a `last_error`
    nobody reads until pull requests silently stop arriving.
    """
    try:
        response = client.get(f"/workspaces/{workspace_slug}")
    except (httpx.HTTPStatusError, retry.ConnectorError):
        return False
    return response.status_code < 400


# ---------------------------------------------------------------------------
# Extract -- pure, reads a stored body
# ---------------------------------------------------------------------------


def extract_pull_request(body: dict, *, marker: str = "") -> PullRequestRecord:
    source = (body.get("source") or {}).get("branch") or {}
    destination = (body.get("destination") or {}).get("branch") or {}
    author = body.get("author") or {}
    state = _STATE.get(body.get("state") or "", "open")
    updated = parse_timestamp(body.get("updated_on"))

    # Bitbucket reports no merge timestamp at all, so this is the last time the
    # pull request changed and an upper bound on when it landed. See the module
    # docstring: the attribution window derives from it, and a wider window is
    # the safer error.
    merged_at = updated if state == "merged" else None

    description = body.get("description") or ""
    # `id` is the number, so it is qualified with the repository's own uuid to
    # make an external id that is actually unique -- see the module docstring.
    repo_uuid = (body.get("repository") or {}).get("uuid") or ""
    number = body.get("id") or ""

    return PullRequestRecord(
        external_id=f"{PROVIDER}:{number}:{repo_uuid}",
        number=int(body["id"]),
        title=body.get("title") or "",
        state=state,
        head_branch=source.get("name") or "",
        base_branch=destination.get("name") or "",
        opened_at=parse_timestamp(body.get("created_on")) or timezone.now(),
        merged_at=merged_at,
        closed_at=updated if state == "closed" else None,
        # `nickname` is the handle; `display_name` is a human name and not an
        # identifier, so it is never used as the login.
        author_login=(author.get("nickname") or "").strip().lower(),
        has_ai_marker=bool(marker) and marker.lower() in description.lower(),
    )


def extract_commit_pairs(body: list) -> list[CommitAuthorPair]:
    """Pairs for the commits Bitbucket actually resolved to an account.

    A commit whose author it could not match carries only the raw string the
    committer typed, which pairs with nothing -- dropped rather than turned into
    an (email, email) pair that would look like evidence.
    """
    pairs: dict[tuple[str, str], CommitAuthorPair] = {}
    for entry in body or []:
        author = entry.get("author") or {}
        match = _RAW_AUTHOR.match(author.get("raw") or "")
        login = ((author.get("user") or {}).get("nickname") or "").strip().lower()
        if not match or not login:
            continue
        email = match.group("email").strip().lower()
        if not email:
            continue
        pairs.setdefault(
            (email, login),
            CommitAuthorPair(
                email=email,
                login=login,
                full_name=match.group("name") or "",
                api_type=(author.get("user") or {}).get("type") or "",
                sha=entry.get("hash") or "",
            ),
        )
    return list(pairs.values())


def extract_commit_shas(body: list) -> list[str]:
    return [entry["hash"] for entry in body or [] if entry.get("hash")]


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


def client_for(token: str, *, connection_id: int = 0) -> BitbucketClient:
    """The registry's uniform way to build this provider's client."""
    return BitbucketClient(token, connection_id=connection_id)


def pull_request_number(body: dict) -> int:
    """`id` is the number here -- there is no separate per-repository counter."""
    return int(body["id"])


def pull_request_id(connection_id: int, repo_key: str, number: int) -> str:
    return domain_id(PROVIDER, "BitbucketPullRequest", connection_id, repo_key, number)


def workspace_repo(repo_key: str) -> str:
    """`bitbucket.org/acme/api` -> `acme/api`.

    Bitbucket workspaces do not nest, so this is always exactly two segments --
    the GitHub shape rather than the GitLab one.
    """
    parts = repo_key.split("/")
    if len(parts) != 3:
        raise ValueError(f"not a host/workspace/name repo key: {repo_key}")
    return "/".join(parts[1:])


_ISO_Z = re.compile(r"Z$")


def parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(_ISO_Z.sub("+00:00", value))
