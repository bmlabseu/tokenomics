"""Google Vertex AI Agent Engine, as a ManagedAgentProvider.

Agent Engine is the `ReasoningEngine` resource -- the product name changed, the
API did not -- and `projects.locations.reasoningEngines.list` on the v1
(GA) surface enumerates every deployment in a project and location.

Usage is the uncomfortable part, and it is worth stating plainly rather than
papering over.

**Vertex publishes no general token count per agent.** The complete set of
metrics on the `aiplatform.googleapis.com/ReasoningEngine` monitored resource
is:

    reasoning_engine/cpu/allocation_time            s{CPU}
    reasoning_engine/memory/allocation_time         GiBy.s
    reasoning_engine/request_count                  1
    reasoning_engine/request_latencies              ms
    reasoning_engine/memory_bank/memory_mutation_count
    reasoning_engine/memory_bank/memory_retrieval_count
    reasoning_engine/memory_bank/memory_lro_latency ms
    reasoning_engine/memory_bank/generate_memories_token_count   1

Exactly one of those counts tokens, and it counts a *subsystem*: the tokens
Memory Bank spends generating memories, split by a `type` label of input or
output. It is not the tokens the agent spends reasoning. This connector reports
it, because it is real per-agent usage from a documented API and pretending it
does not exist helps nobody, but every row is stamped `component=memory_bank`
so it can never be read as the agent's model spend.

Why the agent's own model spend cannot be recovered: those tokens are published
as `aiplatform.googleapis.com/publisher/online_serving/token_count`, on the
`aiplatform.googleapis.com/PublisherModel` resource, whose labels are
`resource_container`, `location`, `publisher`, `model_user_id` and
`model_version_id`. There is no `reasoning_engine_id` among them, and no metric
label carries one. So the join simply does not exist -- publisher token counts
are per project and per model, and attributing them to an agent would mean
dividing a project's entire Gemini bill among whichever agents happened to be
deployed. That is the shape of number this codebase exists to refuse.

Cost is no better. Agent Engine bills on vCPU-seconds and GiB-seconds, and
Google exposes per-resource cost only through the BigQuery billing export, not
through any REST API. `PER_SUBJECT_COST` is therefore not claimed.

Two further limits:

  * **Six weeks of history, full stop.** Cloud Monitoring keeps Google Cloud
    service metrics for six weeks. A window older than that returns an empty
    series rather than an error, so a backfill cannot reach further back no
    matter how patient it is.

  * **The billing basis has nowhere to go.** `UsageRecord` carries tokens and a
    vendor cost. Agent Engine's actual meter -- CPU-seconds and GiB-seconds --
    fits neither field, so this connector does not report the one number that
    genuinely drives the invoice. `reasoning_engine/cpu/allocation_time` and
    `memory/allocation_time` are per-agent, exact, and map one-for-one onto
    Google's billed units, so priced against a dated table they would give an
    exact per-agent Agent Engine cost over plain HTTP. Adding them needs a
    non-token quantity on `UsageRecord`, which is a change to the contract in
    `base.py` rather than a different query, so it is left for that decision.

Not covered here: `projects.locations.agents`, the newer Gemini Enterprise agent
resource. It is a different product surface on a preview base model, and no
usage telemetry for it could be verified, so it is left alone rather than
guessed at.

No `google-cloud-*` packages. Authentication is the documented service-account
JWT-bearer flow -- an RS256 assertion exchanged at the token endpoint for an
access token -- which needs `cryptography` (already present) and nothing else.
"""

from __future__ import annotations

import base64
import json
import logging
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from connectors import retry
from connectors.base import (
    AgentRef,
    BillingMode,
    Capability,
    CredentialError,
    ManagedAgentProvider,
    ProbeResult,
    RateLimited,
    TokenCounts,
    UsageRecord,
    Window,
)
from connectors.ratelimit import acquire

logger = logging.getLogger(__name__)

TOKEN_URI = "https://oauth2.googleapis.com/token"  # noqa: S105 -- a public URL, not a secret
JWT_BEARER_GRANT = "urn:ietf:params:oauth:grant-type:jwt-bearer"
# `reasoningEngines.list` accepts only the full cloud-platform scope -- the API
# publishes no read-only alternative for it, so least privilege has to be done
# with IAM roles on the service account rather than with scopes here.
SCOPES = "https://www.googleapis.com/auth/cloud-platform"
# Google caps an assertion at one hour past `iat`.
ASSERTION_LIFETIME = 3600
# Refresh early: a token that expires mid-page turns a backfill into a 401.
TOKEN_REFRESH_MARGIN = 300

# Vertex AI is regional; the global host does not serve locational resources.
AIPLATFORM_HOST = "https://{location}-aiplatform.googleapis.com"
MONITORING_URL = "https://monitoring.googleapis.com/v3/projects/{project}/timeSeries"

REASONING_ENGINE_RESOURCE = "aiplatform.googleapis.com/ReasoningEngine"
MEMORY_BANK_METRIC = (
    "aiplatform.googleapis.com/reasoning_engine/memory_bank/generate_memories_token_count"
)
# The metric's `type` label. Anything else is a token kind Google added later,
# and it is dropped rather than folded into input -- a new kind silently counted
# as input would move a number nobody asked to move.
TOKEN_TYPES = {"input": "input", "output": "output"}

DAY_SECONDS = 86_400
PAGE_SIZE = 500

# Cloud Monitoring read quotas are generous; this exists to keep a backfill from
# monopolising the project's quota rather than to avoid a documented ceiling.
TARGET_RPS = 10.0


class GoogleAuthError(CredentialError):
    """The service account key is malformed, revoked, or lacks the API."""


@dataclass(frozen=True, slots=True)
class ServiceAccountKey:
    """The fields of a service-account JSON key that the JWT flow needs."""

    client_email: str
    private_key: str
    project_id: str = ""
    private_key_id: str = ""

    @classmethod
    def from_json(cls, blob: str) -> ServiceAccountKey:
        try:
            data = json.loads(blob)
        except ValueError as exc:
            raise GoogleAuthError("The service account credential is not valid JSON") from exc

        missing = [f for f in ("client_email", "private_key") if not data.get(f)]
        if missing:
            raise GoogleAuthError(
                f"The service account key is missing {', '.join(missing)}. This wants the JSON "
                "key file for a service account, not an API key or an OAuth client secret."
            )
        return cls(
            client_email=data["client_email"],
            private_key=data["private_key"],
            project_id=data.get("project_id") or "",
            private_key_id=data.get("private_key_id") or "",
        )


# --------------------------------------------------------------------------
# Auth
# --------------------------------------------------------------------------


def _b64url(raw: bytes) -> bytes:
    """JWS base64url: no padding, per RFC 7515."""
    return base64.urlsafe_b64encode(raw).rstrip(b"=")


def signed_assertion(
    key: ServiceAccountKey, *, scopes: str = SCOPES, now: int | None = None
) -> str:
    """Build the RS256 JWT that is traded for an access token."""
    issued = now if now is not None else int(time.time())
    header: dict[str, str] = {"alg": "RS256", "typ": "JWT"}
    if key.private_key_id:
        # Lets Google pick the right key while the previous one is still valid,
        # which is the only thing that makes key rotation non-disruptive.
        header["kid"] = key.private_key_id

    claims = {
        "iss": key.client_email,
        "scope": scopes,
        "aud": TOKEN_URI,
        "iat": issued,
        "exp": issued + ASSERTION_LIFETIME,
    }

    signing_input = b".".join(
        _b64url(json.dumps(part, separators=(",", ":")).encode()) for part in (header, claims)
    )
    try:
        private_key = serialization.load_pem_private_key(key.private_key.encode(), password=None)
    except (ValueError, TypeError) as exc:
        raise GoogleAuthError(f"The service account private key could not be read: {exc}") from exc

    signature = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input.decode()}.{_b64url(signature).decode()}"


# --------------------------------------------------------------------------
# Provider
# --------------------------------------------------------------------------


class VertexProvider(ManagedAgentProvider):
    key = "google_vertex_agent_engine"
    display_name = "Google Vertex AI — Agent Engine"
    namespace = "google_vertex"
    capabilities = frozenset(
        {
            # Real, but narrow: the Memory Bank token metric is published per
            # ReasoningEngine with an input/output split. Every row says which
            # component it came from so the narrowness travels with the number.
            Capability.PER_SUBJECT_USAGE,
            # A day is not settled the moment it ends -- Cloud Monitoring
            # documents ingestion lag in the tens of seconds to minutes per
            # metric, so a same-day read must be re-fetched rather than appended.
            Capability.RESTATES,
            # Withheld, each for a verified reason:
            #
            # PER_MODEL -- no ReasoningEngine metric carries a model label, and
            #   publisher token counts live on a PublisherModel resource whose
            #   labels contain no reasoning_engine_id. The join does not exist.
            # PER_SUBJECT_COST -- Agent Engine meters vCPU-seconds and
            #   GiB-seconds, and per-resource cost is only in the BigQuery
            #   billing export, never in a REST response.
            # BILLING_MODE -- nothing distinguishes committed-use from
            #   on-demand here.
            # TOOL_OUTCOMES -- request_count carries an HTTP response code, not
            #   a tool or an outcome.
            # HOURLY -- Cloud Monitoring would align to 3600s happily, but this
            #   connector emits whole UTC days and a capability is a promise
            #   about fetch().
        }
    )

    # Google keeps Google Cloud service metrics for six weeks. There is no
    # documented per-request interval cap, so the chunk is set to the retention
    # window: asking for anything older returns an empty series rather than an
    # error, and this way that shows up as one obviously empty chunk instead of
    # a silently short read.
    max_window_days = 42

    @classmethod
    def from_config(cls, *, creds: dict, config: dict, tenant_id: int | None = None):
        key = ServiceAccountKey.from_json(creds["service_account_json"])
        return cls(
            key,
            project_id=config.get("project_id") or key.project_id,
            location=config.get("location") or "us-central1",
            tenant_id=tenant_id,
        )

    def __init__(
        self,
        key: ServiceAccountKey,
        *,
        project_id: str = "",
        location: str = "us-central1",
        tenant_id: int | None = None,
        timeout: float = 30.0,
    ):
        self.service_account = key
        self.project_id = project_id or key.project_id
        if not self.project_id:
            raise GoogleAuthError("No project id: pass project_id or use a key that carries one")
        self.location = location
        self.tenant_id = tenant_id
        self.timeout = timeout
        self._token: str = ""
        self._token_expires_at: float = 0.0

    # -- transport ---------------------------------------------------------

    def _pace(self) -> None:
        if self.tenant_id is not None:
            acquire(f"google:vertex:{self.tenant_id}", rate_per_second=TARGET_RPS, burst=20)

    def _access_token(self, http: httpx.Client) -> str:
        if self._token and time.monotonic() < self._token_expires_at:
            return self._token

        assertion = signed_assertion(self.service_account)
        response = http.post(
            TOKEN_URI,
            data={"grant_type": JWT_BEARER_GRANT, "assertion": assertion},
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
        if response.status_code >= 400:
            # Google returns {"error": "...", "error_description": "..."} here,
            # and the description is usually the whole diagnosis -- a clock skew,
            # a disabled key, an API that was never enabled on the project.
            detail = ""
            try:
                body = response.json()
                detail = body.get("error_description") or body.get("error") or ""
            except ValueError:
                detail = response.text[:200]
            raise GoogleAuthError(f"Token exchange failed ({response.status_code}): {detail}")

        body = response.json()
        self._token = body.get("access_token") or ""
        if not self._token:
            raise GoogleAuthError("Token exchange returned no access_token")
        lifetime = int(body.get("expires_in") or ASSERTION_LIFETIME)
        self._token_expires_at = time.monotonic() + max(lifetime - TOKEN_REFRESH_MARGIN, 60)
        return self._token

    def _get(self, http: httpx.Client, url: str, params: dict[str, Any]) -> dict:
        self._pace()
        token = self._access_token(http)
        response = retry.get(http, url, params=params, headers={"authorization": f"Bearer {token}"})

        if response.status_code in (401, 403):
            raise GoogleAuthError(
                f"Google rejected the request ({response.status_code}) for {url}. The service "
                "account needs roles/aiplatform.viewer and roles/monitoring.viewer on "
                f"{self.project_id}, and both APIs must be enabled on the project."
            )
        if response.status_code == 429:
            raise RateLimited(int(response.headers.get("retry-after", 60)))
        response.raise_for_status()
        return response.json()

    # -- contract ----------------------------------------------------------

    def probe(self) -> ProbeResult:
        """Exercise both APIs, because a role granting one and not the other
        yields a complete agent roster with no usage against it -- which reads
        as a quiet month rather than a missing permission."""
        try:
            with httpx.Client(timeout=self.timeout) as http:
                engines = list(self._engines(http))
                # A one-day probe window is enough to prove the read works
                # without pulling a period.
                yesterday = date.today() - timedelta(days=1)
                series = self._series(http, Window(yesterday, yesterday))
        except CredentialError as exc:
            return ProbeResult(ok=False, hint=str(exc))
        except RateLimited:
            return ProbeResult(ok=True, hint="Rate limited while probing; the key is valid.")
        except (httpx.HTTPError, retry.ConnectorError) as exc:
            return ProbeResult(ok=False, hint=f"Could not reach Google Cloud: {exc}")

        detail = {
            "project": self.project_id,
            "location": self.location,
            "agents": str(len(engines)),
            "series": str(len(series)),
        }
        if not engines:
            return ProbeResult(
                ok=True,
                hint=(
                    f"The key works, but no Agent Engine deployment exists in {self.location}. "
                    "Agent Engine is regional -- check the location."
                ),
                detail=detail,
            )
        return ProbeResult(ok=True, detail=detail)

    def discover(self) -> Iterable[AgentRef]:
        with httpx.Client(timeout=self.timeout) as http:
            yield from self._engines(http)

    def fetch(
        self, window: Window, agents: Iterable[AgentRef] | None = None
    ) -> Iterable[UsageRecord]:
        wanted = {a.external_id for a in agents} if agents is not None else None

        with httpx.Client(timeout=self.timeout) as http:
            for chunk in self.windows(window):
                for series in self._series(http, chunk):
                    external_id = _subject_id(
                        series.project, series.location, series.reasoning_engine_id
                    )
                    if wanted is not None and external_id not in wanted:
                        continue
                    yield from _records(series, external_id, self.namespace)

    # -- discovery ---------------------------------------------------------

    def _engines(self, http: httpx.Client) -> Iterator[AgentRef]:
        url = (
            f"{AIPLATFORM_HOST.format(location=self.location)}"
            f"/v1/projects/{self.project_id}/locations/{self.location}/reasoningEngines"
        )
        token: str | None = None

        while True:
            params: dict[str, Any] = {"pageSize": PAGE_SIZE}
            if token:
                params["pageToken"] = token
            body = self._get(http, url, params)

            for engine in body.get("reasoningEngines") or []:
                name = engine.get("name") or ""
                engine_id = name.rsplit("/", 1)[-1] if name else ""
                if not engine_id:
                    continue
                spec = engine.get("spec") or {}
                yield AgentRef(
                    external_id=_subject_id(self.project_id, self.location, engine_id),
                    display_name=engine.get("displayName") or engine_id,
                    placement={
                        "platform": "vertex-agent-engine",
                        "project": self.project_id,
                        "location": self.location,
                        "reasoning_engine_id": engine_id,
                        "resource_name": name,
                        "framework": spec.get("agentFramework") or "",
                    },
                )

            token = body.get("nextPageToken")
            if not token:
                return

    # -- usage -------------------------------------------------------------

    def _series(self, http: httpx.Client, window: Window) -> list[_Series]:
        url = MONITORING_URL.format(project=self.project_id)
        start = datetime.combine(window.start, datetime.min.time(), tzinfo=UTC)
        # The interval end is exclusive of the next bucket, so ask past the last
        # day or it never lands.
        end = datetime.combine(window.end + timedelta(days=1), datetime.min.time(), tzinfo=UTC)

        found: list[_Series] = []
        token: str | None = None

        while True:
            params: dict[str, Any] = {
                "filter": (
                    f'metric.type = "{MEMORY_BANK_METRIC}" '
                    f'AND resource.type = "{REASONING_ENGINE_RESOURCE}"'
                ),
                "interval.startTime": _rfc3339(start),
                "interval.endTime": _rfc3339(end),
                # ALIGN_SUM on a DELTA metric adds the deltas inside each bucket,
                # which is the day's total. ALIGN_MEAN would return a per-sample
                # average -- a plausible-looking number orders of magnitude out.
                "aggregation.alignmentPeriod": f"{DAY_SECONDS}s",
                "aggregation.perSeriesAligner": "ALIGN_SUM",
                # No crossSeriesReducer on purpose: reducing across series would
                # collapse the resource and metric labels that carry the agent id
                # and the input/output split, which is the whole payload.
                "view": "FULL",
                "pageSize": PAGE_SIZE,
            }
            if token:
                params["pageToken"] = token
            body = self._get(http, url, params)

            # Both of these mean "some of your data is missing". Returning the
            # rest would be a short read indistinguishable from a complete one.
            if body.get("unreachable"):
                raise retry.ConnectorError(
                    f"Cloud Monitoring could not reach {body['unreachable']}; "
                    f"{window.start}..{window.end} would be incomplete"
                )
            if body.get("executionErrors"):
                raise retry.ConnectorError(
                    f"Cloud Monitoring reported query errors for "
                    f"{window.start}..{window.end}: {body['executionErrors']}"
                )

            for raw in body.get("timeSeries") or []:
                series = _parse_series(raw)
                if series is not None:
                    found.append(series)

            token = body.get("nextPageToken")
            if not token:
                return found


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Series:
    project: str
    location: str
    reasoning_engine_id: str
    token_field: str
    points: list[tuple[date, int]]


def _subject_id(project: str, location: str, engine_id: str) -> str:
    """Composite, because a bare numeric engine id is only unique in its project.

    Cloud Monitoring hands back `resource_container` and `location` alongside
    `reasoning_engine_id` for nothing, and a tenant with two projects wired up
    would otherwise merge two unrelated deployments into one subject -- a wrong
    number that nothing would ever raise.
    """
    return f"{project}/{location}/{engine_id}"


def _rfc3339(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_series(raw: dict) -> _Series | None:
    labels = (raw.get("metric") or {}).get("labels") or {}
    field = TOKEN_TYPES.get((labels.get("type") or "").lower())
    if field is None:
        logger.info("Ignoring unknown Agent Engine token type %r", labels.get("type"))
        return None

    resource = (raw.get("resource") or {}).get("labels") or {}
    engine_id = resource.get("reasoning_engine_id") or ""
    if not engine_id:
        return None

    points: list[tuple[date, int]] = []
    for point in raw.get("points") or []:
        day = _point_day(point.get("interval") or {})
        value = _point_value(point.get("value") or {})
        if day is not None and value is not None:
            points.append((day, value))

    return _Series(
        project=resource.get("resource_container") or "",
        location=resource.get("location") or "",
        reasoning_engine_id=engine_id,
        token_field=field,
        points=points,
    )


def _point_day(interval: dict) -> date | None:
    """An aligned bucket is labelled by where it starts, not where it ends.

    Using endTime would file every day's usage under the following day, which is
    the kind of off-by-one that only shows up as a weekend that starts on Sunday.
    """
    stamp = interval.get("startTime") or ""
    if stamp:
        return _parse_time(stamp)
    end = _parse_time(interval.get("endTime") or "")
    return end - timedelta(days=1) if end else None


def _parse_time(stamp: str) -> date | None:
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(UTC).date()
    except ValueError:
        return None


def _point_value(value: dict) -> int | None:
    """int64 arrives as a JSON *string*, which is protobuf's rule, not a quirk."""
    if "int64Value" in value:
        try:
            return int(value["int64Value"])
        except (TypeError, ValueError):
            return None
    if "doubleValue" in value:
        try:
            return round(float(value["doubleValue"]))
        except (TypeError, ValueError):
            return None
    return None


def _records(series: _Series, external_id: str, namespace: str) -> Iterator[UsageRecord]:
    subject = AgentRef(external_id=external_id).as_subject(namespace)
    for day, value in series.points:
        yield UsageRecord(
            day=day,
            subject=subject,
            # Deliberately empty. The metric carries no model label, and naming
            # a plausible Gemini model here would be a guess wearing a fact's
            # clothes.
            model="",
            tokens=TokenCounts(**{series.token_field: value}),
            # Agent Engine has no seat and no notional pricing; it is metered
            # compute. The tokens themselves are metered too, but which
            # commitment they draw against is not visible here.
            billing_mode=BillingMode.UNKNOWN,
            # Cloud Monitoring reports counts, never money.
            cost_vendor_micros=None,
            dimensions={
                "platform": "vertex-agent-engine",
                "project": series.project,
                "location": series.location,
                # The load-bearing label. These tokens are Memory Bank's, not the
                # agent's reasoning, and the row must say so wherever it lands.
                "component": "memory_bank",
            },
        )
