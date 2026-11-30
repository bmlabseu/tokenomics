"""AWS Bedrock agents, as a ManagedAgentProvider.

Two unrelated things deploy agents under the Bedrock name, and they report so
differently that treating them as one source would invent numbers:

  * **Bedrock Agents** (`bedrock-agent` control plane, `ListAgents`). Token
    counts land in the `AWS/Bedrock/Agents` CloudWatch namespace, and -- this is
    the whole reason this connector is worth building -- `InputTokenCount` and
    `OutputTokenCount` are published against an `(Operation, AgentAliasArn,
    ModelId)` dimension set. That is genuine per-agent, per-model token
    attribution, from a documented API.

  * **AgentCore Runtime** (`bedrock-agentcore-control`, `ListAgentRuntimes`).
    Its vended metrics, in `AWS/Bedrock-AgentCore`, count invocations, sessions,
    errors, latency, `CPUUsed-vCPUHours` and `MemoryUsed-GBHours` -- and **no
    tokens at all**. AgentCore Runtime bills for compute, not for model usage.
    Model spend made by code running inside a runtime surfaces in `AWS/Bedrock`
    under a `ModelId` dimension with nothing linking it back to the runtime that
    caused it, and the `InvokeAgentRuntime` spans carry no token attributes
    either. Tokens exist there only if the agent's own framework was
    instrumented to emit them, which is not something this connector can assume.

So AgentCore runtimes are discovered but never produce usage rows. That is
deliberate rather than unfinished: `discover()` is separate from `fetch()` so a
deployment with no reportable spend stays a coverage fact instead of an absence
(docs/subject-model.md), and emitting zeros for them would turn "we cannot see
this" into "this is zero", which is the failure this codebase exists to avoid.

Two things are absent from AWS entirely, and are therefore not claimed:

  * **Per-agent cost.** Cost Explorer's `GetCostAndUsage` groups by a closed
    list of twelve dimensions -- `SERVICE`, `USAGE_TYPE`, `OPERATION` and so on.
    None of them is an agent or a model, `RESOURCE_ID` grouping is unavailable
    for Bedrock, and invoking an agent carries no charge of its own: the spend
    lands as ordinary model inference with no agent identifier attached. No
    per-agent dollar figure can be read back from AWS at any granularity. Ours
    is derived from these token counts and our own dated price table, which is
    what invariant 5 asks for regardless.

  * **Per-agent usage in the plain `AWS/Bedrock` namespace.** Its only dimension
    is `ModelId` (plus `ImageSize`/`BucketedStepSize` for image counts), so it
    answers "what did this account spend on this model" and never "which agent".
    Reading it here would silently attribute every direct `InvokeModel` call in
    the account to whichever agent happened to be nearby.

Three limitations to know before trusting a number from here:

  * **Cache tokens are invisible per agent.** `AWS/Bedrock` publishes
    `CacheReadInputTokens` and `CacheWriteInputTokens`, but the per-agent
    namespace publishes only `InputTokenCount` and `OutputTokenCount`. AWS's own
    billing guidance is that all four token types must be accounted for or usage
    will not reconcile to the invoice, so a derived per-agent cost from this
    connector is a floor, not a total, for any agent using prompt caching.

  * **Backfills go stale silently.** The dimension values to query are
    enumerated with `ListMetrics`, which by documented design omits any metric
    that has not reported data in the past two weeks. A cold backfill reaching
    further back finds nothing to query and under-reports without an error. A
    connector syncing at least fortnightly never meets this; a first-ever import
    of last year's spend does.

  * **An agent can be silently mute.** These metrics are published by the
    agent's own service role, so a role missing `cloudwatch:PutMetricData` for
    the `AWS/Bedrock/Agents` namespace produces an agent that reports zero
    forever. `probe()` reports the agent count and the reporting-metric count
    separately so the two cases can be told apart.

Bedrock Agents is now marketed as "Bedrock Agents Classic" and is closed to new
customers; AgentCore Runtime is where new deployments go. That the newer of the
two is the one with no token telemetry is worth knowing before promising a
per-agent figure to anyone.

No boto3. Requests are signed with SigV4 here, against `httpx`, because the hook
and the backend both hold the line that a dependency needs a reason you would
defend in review, and "the algorithm is forty lines and has published test
vectors" is not one.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from urllib.parse import quote

import httpx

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

# The three services this connector talks to. `signing_name` is not always the
# endpoint prefix -- `bedrock-agent` signs as `bedrock` and
# `bedrock-agentcore-control` signs as `bedrock-agentcore` -- and getting it
# wrong produces a SignatureDoesNotMatch that reads like a bad credential.
BEDROCK_AGENT_HOST = "bedrock-agent.{region}.amazonaws.com"
BEDROCK_AGENT_SIGNING_NAME = "bedrock"
AGENTCORE_HOST = "bedrock-agentcore-control.{region}.amazonaws.com"
AGENTCORE_SIGNING_NAME = "bedrock-agentcore"
CLOUDWATCH_HOST = "monitoring.{region}.amazonaws.com"
CLOUDWATCH_SIGNING_NAME = "monitoring"

# CloudWatch accepts JSON 1.0 behind an X-Amz-Target header, and the API
# reference now writes every GetMetricData and ListMetrics sample as a JSON
# object rather than the Query form it used for a decade. The older
# `Action=...&Version=2010-08-01` form still works and returns XML; we take JSON
# because parsing it needs no XML namespace handling and no guessing about
# whether a timestamp arrived as epoch or ISO. If AWS ever withdraws it the
# failure is an HTTP error on the next sync, not a wrong number on a dashboard,
# which is the right way round for a bet like this.
CLOUDWATCH_TARGET_PREFIX = "GraniteServiceVersion20100801"

AGENT_METRIC_NAMESPACE = "AWS/Bedrock/Agents"
# The per-agent dimension. Filtering ListMetrics by name alone (no value) keeps
# the enumeration to the metrics that actually carry agent granularity.
AGENT_DIMENSION = "AgentAliasArn"

# Compared lowercased on purpose. The AWS user guide's metric table spells the
# output metric `outputTokenCount` while its dimension table spells it
# `OutputTokenCount`; querying the wrong casing returns no data and no error,
# which would show up as an agent that only ever consumed input tokens.
TOKEN_METRICS = {"inputtokencount": "input", "outputtokencount": "output"}

# AgentCore Runtime's resource meters, named exactly as the AgentCore guide's
# vended-metrics table names them.
#
# The *namespace* is deliberately not hard-coded. The guide states one only for
# `ActiveSessionCount` (`AWS/Bedrock-AgentCore`) and never for these two, and a
# namespace we inferred would make the connector query nothing at all, silently,
# for as long as the guess was wrong. So the names -- which are documented -- go
# out as a `ListMetrics` filter and the namespace comes back with the answer.
RUNTIME_DIMENSION = "Resource"
# A customer may publish a metric of the same name into a namespace of their
# own. Requiring AgentCore in the name keeps their series out of AWS's meter.
AGENTCORE_NAMESPACE_HINT = "agentcore"

# AWS meters AgentCore in vCPU-hours and GB-hours; Vertex meters the same idea in
# CPU-seconds. Normalising the time base to seconds is exact -- an hour is 3600
# seconds, and the multiply happens once, on the way into integer micros -- so
# one rollup can add compute across both clouds.
#
# The memory base is *not* normalised. AWS bills GB-hours and Google bills
# GiB-seconds, and a GiB is 1.073741824 GB; folding them into one key would bury
# a 7% error in a unit name. They stay `gb_seconds` and `gib_seconds`.
_MICROS = 1_000_000
_HOUR_MICRO_SECONDS = 3_600 * _MICROS

#: documented metric name -> (quantity unit key, micros of that unit per raw 1.0)
COMPUTE_METRICS = {
    "CPUUsed-vCPUHours": ("vcpu_seconds", _HOUR_MICRO_SECONDS),
    "MemoryUsed-GBHours": ("gb_seconds", _HOUR_MICRO_SECONDS),
}
# Matched lowercased, for the same reason the token metrics are.
_COMPUTE_BY_LOWER = {name.lower(): spec for name, spec in COMPUTE_METRICS.items()}

# Documented GetMetricData ceilings: 500 MetricDataQuery structures per call,
# 100,800 data points per call.
MAX_QUERIES_PER_CALL = 500
MAX_DATAPOINTS_PER_CALL = 100_800

DAY_SECONDS = 86_400
# ListAgents caps a page at 10 whatever maxResults says; ListAgentRuntimes caps
# maxResults itself at 100. Both are paged to exhaustion regardless.
AGENT_PAGE_SIZE = 10
RUNTIME_PAGE_SIZE = 100

# GetMetricData is documented at 50 TPS and ListMetrics well below that. A fifth
# of the ceiling leaves room for whatever else the account is doing with
# CloudWatch, which is usually alarms we must not starve.
TARGET_RPS = 10.0


class AwsAuthError(CredentialError):
    """SigV4 was rejected, or the role cannot read what this connector needs."""


@dataclass(frozen=True, slots=True)
class AwsCredentials:
    access_key_id: str
    secret_access_key: str
    # Present for assume-role credentials. It must be signed, not merely sent:
    # some services reject a token that was added after the signature.
    session_token: str | None = None


# --------------------------------------------------------------------------
# SigV4
# --------------------------------------------------------------------------


def sigv4_headers(
    credentials: AwsCredentials,
    *,
    method: str,
    host: str,
    path: str,
    query: str = "",
    body: bytes = b"",
    headers: dict[str, str] | None = None,
    service: str,
    region: str,
    now: datetime | None = None,
) -> dict[str, str]:
    """Return the headers that make a request authentic, `Authorization` included.

    Only `host`, `x-amz-date`, the caller's headers and (when present)
    `x-amz-security-token` are signed. Signing anything extra of our own would
    change SignedHeaders and break against AWS's published test vectors, which
    is the only way we can check this offline.
    """
    moment = now or datetime.now(UTC)
    amz_date = moment.strftime("%Y%m%dT%H%M%SZ")
    datestamp = moment.strftime("%Y%m%d")

    signed = {k.lower(): " ".join(str(v).split()) for k, v in (headers or {}).items()}
    signed["host"] = host
    signed["x-amz-date"] = amz_date
    if credentials.session_token:
        signed["x-amz-security-token"] = credentials.session_token

    names = sorted(signed)
    canonical_headers = "".join(f"{name}:{signed[name]}\n" for name in names)
    signed_headers = ";".join(names)
    payload_hash = hashlib.sha256(body).hexdigest()

    canonical_request = "\n".join(
        [
            method.upper(),
            _canonical_path(path),
            query,
            canonical_headers,
            signed_headers,
            payload_hash,
        ]
    )

    scope = f"{datestamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode()).hexdigest(),
        ]
    )

    key = f"AWS4{credentials.secret_access_key}".encode()
    for part in (datestamp, region, service, "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, string_to_sign.encode(), hashlib.sha256).hexdigest()

    signed["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={credentials.access_key_id}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    # httpx sets Host itself; returning it would send it twice.
    signed.pop("host")
    return signed


def _canonical_path(path: str) -> str:
    """URI-encode every byte except the unreserved set, leaving `/` alone."""
    return quote(path or "/", safe="/-._~")


# --------------------------------------------------------------------------
# Provider
# --------------------------------------------------------------------------


class BedrockProvider(ManagedAgentProvider):
    key = "aws_bedrock"
    display_name = "AWS Bedrock — deployed agents"
    namespace = "aws_bedrock"
    capabilities = frozenset(
        {
            # `AWS/Bedrock/Agents` publishes token counts per AgentAliasArn.
            Capability.PER_SUBJECT_USAGE,
            # ...and per ModelId within that same dimension set.
            Capability.PER_MODEL,
            # CloudWatch keeps filling in a period after the fact -- a metric
            # takes up to 15 minutes to appear, and AgentCore documents resource
            # telemetry as up to 60 minutes late. A day fetched at 23:59 is not
            # the day you get tomorrow, so the pipeline must re-fetch rather than
            # append.
            Capability.RESTATES,
            # Withheld, each for a reason rather than an omission:
            #
            # PER_SUBJECT_COST -- Cost Explorer has no agent dimension and
            #   Bedrock publishes no agent cost allocation tag. AWS cannot tell
            #   us what one agent cost at any granularity.
            # BILLING_MODE -- nothing in the metric distinguishes on-demand from
            #   provisioned throughput, so every row would have to guess between
            #   METERED and COMMITTED.
            # TOOL_OUTCOMES -- the agent metrics count invocations and errors,
            #   never which tool ran or whether it succeeded.
            # HOURLY -- CloudWatch would serve Period=3600 happily for 455 days,
            #   but this connector buckets to whole UTC days, and a capability is
            #   a promise about what comes out of fetch().
        }
    )

    # GetMetricData has no calendar limit; the binding one is 100,800 data
    # points per call against 500 batched queries. At one point per day that is
    # 201 days before a response starts paginating, so chunk below it and the
    # window is never quietly truncated.
    max_window_days = MAX_DATAPOINTS_PER_CALL // MAX_QUERIES_PER_CALL

    @classmethod
    def from_config(cls, *, creds: dict, config: dict, tenant_id: int | None = None):
        return cls(
            AwsCredentials(
                access_key_id=creds["access_key_id"],
                secret_access_key=creds["secret_access_key"],
                session_token=creds.get("session_token"),
            ),
            region=config["region"],
            tenant_id=tenant_id,
        )

    def __init__(
        self,
        credentials: AwsCredentials,
        *,
        region: str,
        include_agentcore: bool = True,
        tenant_id: int | None = None,
        timeout: float = 30.0,
    ):
        self.credentials = credentials
        self.region = region
        self.include_agentcore = include_agentcore
        self.tenant_id = tenant_id
        self.timeout = timeout

    # -- transport ---------------------------------------------------------

    def _pace(self) -> None:
        if self.tenant_id is not None:
            acquire(f"aws:bedrock:{self.tenant_id}", rate_per_second=TARGET_RPS, burst=20)

    def _call(
        self,
        http: httpx.Client,
        *,
        host_template: str,
        signing_name: str,
        path: str,
        payload: dict | None,
        query: str = "",
        target: str | None = None,
    ) -> dict:
        """One signed POST. Every AWS operation used here is a POST.

        `payload=None` means the operation takes no request body at all, which
        `ListAgentRuntimes` genuinely does -- its parameters live in the query
        string. The distinction matters because the payload hash then has to be
        the hash of the empty string rather than of `{}`, and getting that wrong
        yields SignatureDoesNotMatch rather than a validation error naming the
        problem.
        """
        self._pace()

        host = host_template.format(region=self.region)
        body = b"" if payload is None else json.dumps(payload).encode()
        headers: dict[str, str] = {}
        if payload is not None:
            headers["content-type"] = "application/x-amz-json-1.0" if target else "application/json"
        if target:
            headers["x-amz-target"] = f"{CLOUDWATCH_TARGET_PREFIX}.{target}"

        signed = sigv4_headers(
            self.credentials,
            method="POST",
            host=host,
            path=path,
            query=query,
            body=body,
            headers=headers,
            service=signing_name,
            region=self.region,
        )
        url = f"https://{host}{path}" + (f"?{query}" if query else "")
        response = _post(http, url, content=body, headers={**headers, **signed})

        if response.status_code in (401, 403):
            raise AwsAuthError(
                f"{host} rejected the request ({response.status_code}). The credential needs "
                "bedrock:ListAgents, bedrock-agentcore:ListAgentRuntimes, "
                "cloudwatch:ListMetrics and cloudwatch:GetMetricData."
            )
        if response.status_code == 429:
            raise RateLimited(int(response.headers.get("retry-after", 60)))
        response.raise_for_status()
        return response.json()

    # -- contract ----------------------------------------------------------

    def probe(self) -> ProbeResult:
        """Check both halves, because fetch() needs both and they fail apart.

        A role that can list agents but not read CloudWatch produces a full
        agent roster with no spend against it, which looks like a quiet month
        rather than a missing permission.
        """
        try:
            with httpx.Client(timeout=self.timeout) as http:
                agents = list(self._bedrock_agents(http))
                metrics = self._series(http)
        except CredentialError as exc:
            return ProbeResult(ok=False, hint=str(exc))
        except RateLimited:
            return ProbeResult(ok=True, hint="Rate limited while probing; the credential is valid.")
        except (httpx.HTTPError, retry.ConnectorError) as exc:
            return ProbeResult(ok=False, hint=f"Could not reach AWS in {self.region}: {exc}")

        detail = {
            "region": self.region,
            "agents": str(len(agents)),
            "reporting_metrics": str(len(metrics)),
        }
        if agents and not metrics:
            return ProbeResult(
                ok=True,
                hint=(
                    "The credential works and agents exist, but nothing has published a "
                    "metric in the past two weeks, so there is nothing to pull yet."
                ),
                detail=detail,
            )
        return ProbeResult(ok=True, detail=detail)

    def discover(self) -> Iterable[AgentRef]:
        with httpx.Client(timeout=self.timeout) as http:
            yield from self._bedrock_agents(http)
            if self.include_agentcore:
                yield from self._agentcore_runtimes(http)

    def fetch(
        self, window: Window, agents: Iterable[AgentRef] | None = None
    ) -> Iterable[UsageRecord]:
        wanted = {a.external_id for a in agents} if agents is not None else None

        with httpx.Client(timeout=self.timeout) as http:
            metrics = [
                m for m in self._series(http) if wanted is None or m.agent_external_id in wanted
            ]
            if not metrics:
                return

            for chunk in self.windows(window):
                yield from self._usage(http, chunk, metrics)

    # -- discovery ---------------------------------------------------------

    def _bedrock_agents(self, http: httpx.Client) -> Iterator[AgentRef]:
        token: str | None = None
        while True:
            payload: dict[str, object] = {"maxResults": AGENT_PAGE_SIZE}
            if token:
                payload["nextToken"] = token
            body = self._call(
                http,
                host_template=BEDROCK_AGENT_HOST,
                signing_name=BEDROCK_AGENT_SIGNING_NAME,
                path="/agents/",
                payload=payload,
            )

            for summary in body.get("agentSummaries") or []:
                agent_id = summary.get("agentId") or ""
                if not agent_id:
                    continue
                yield AgentRef(
                    external_id=_agent_subject_id(agent_id),
                    display_name=summary.get("agentName") or agent_id,
                    placement={
                        "platform": "bedrock-agents",
                        "region": self.region,
                        "agent_id": agent_id,
                        "status": summary.get("agentStatus") or "",
                        "latest_version": summary.get("latestAgentVersion") or "",
                    },
                )

            token = body.get("nextToken")
            if not token:
                return

    def _agentcore_runtimes(self, http: httpx.Client) -> Iterator[AgentRef]:
        """Discovered for coverage only; these never yield a usage row.

        A 404 means AgentCore is not offered in this region, which is an absence
        of the service rather than an absence of data. Anything else -- an
        AccessDenied in particular -- is allowed to raise, because swallowing it
        would drop a whole family of deployments off the roster silently.
        """
        token: str | None = None
        while True:
            # Sorted by key, because that is what the canonical query string in
            # the signature requires and building it twice invites them to drift.
            params = {"maxResults": str(RUNTIME_PAGE_SIZE)}
            if token:
                params["nextToken"] = token
            query = "&".join(
                f"{quote(k, safe='-._~')}={quote(v, safe='-._~')}"
                for k, v in sorted(params.items())
            )
            try:
                body = self._call(
                    http,
                    host_template=AGENTCORE_HOST,
                    signing_name=AGENTCORE_SIGNING_NAME,
                    path="/runtimes/",
                    payload=None,
                    query=query,
                )
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 404:
                    logger.info("AgentCore is not available in %s; skipping", self.region)
                    return
                raise

            for runtime in body.get("agentRuntimes") or []:
                runtime_id = runtime.get("agentRuntimeId") or ""
                if not runtime_id:
                    continue
                yield AgentRef(
                    external_id=_runtime_subject_id(runtime_id),
                    display_name=runtime.get("agentRuntimeName") or runtime_id,
                    placement={
                        "platform": "agentcore-runtime",
                        "region": self.region,
                        "arn": runtime.get("agentRuntimeArn") or "",
                        "status": runtime.get("status") or "",
                        "version": runtime.get("agentRuntimeVersion") or "",
                    },
                )

            token = body.get("nextToken")
            if not token:
                return

    # -- usage -------------------------------------------------------------

    def _series(self, http: httpx.Client) -> list[_AgentMetric]:
        """Every series CloudWatch will serve for an agent in this region.

        Two enumerations, because the two families publish nothing in common: an
        agent's tokens are keyed by an alias ARN in a namespace we know, and a
        runtime's compute is keyed by a runtime ARN in a namespace we have to be
        told. Neither set of dimension values can be constructed -- ModelId in
        particular is whatever the agent happened to invoke -- so both are read
        back rather than guessed.
        """
        found = list(
            self._list_metrics(
                http,
                _parse_agent_metric,
                namespace=AGENT_METRIC_NAMESPACE,
                dimension=AGENT_DIMENSION,
            )
        )
        if self.include_agentcore:
            for name in COMPUTE_METRICS:
                found.extend(
                    self._list_metrics(
                        http, _parse_runtime_metric, metric_name=name, dimension=RUNTIME_DIMENSION
                    )
                )
        return found

    def _list_metrics(
        self,
        http: httpx.Client,
        parse: Callable[[dict], _AgentMetric | None],
        *,
        dimension: str,
        namespace: str | None = None,
        metric_name: str | None = None,
    ) -> Iterator[_AgentMetric]:
        """Paged ListMetrics. Filtering on the dimension *name* alone keeps this
        to the series that carry per-agent granularity."""
        token: str | None = None

        while True:
            payload: dict[str, object] = {"Dimensions": [{"Name": dimension}]}
            if namespace:
                payload["Namespace"] = namespace
            if metric_name:
                payload["MetricName"] = metric_name
            if token:
                payload["NextToken"] = token
            body = self._call(
                http,
                host_template=CLOUDWATCH_HOST,
                signing_name=CLOUDWATCH_SIGNING_NAME,
                path="/",
                payload=payload,
                target="ListMetrics",
            )

            for metric in body.get("Metrics") or []:
                parsed = parse(metric)
                if parsed is not None:
                    yield parsed

            token = body.get("NextToken")
            if not token:
                return

    def _usage(
        self, http: httpx.Client, window: Window, metrics: list[_AgentMetric]
    ) -> Iterator[UsageRecord]:
        start = datetime.combine(window.start, datetime.min.time(), tzinfo=UTC)
        # EndTime is exclusive, so the last day only lands if we ask past it.
        end = datetime.combine(window.end + timedelta(days=1), datetime.min.time(), tzinfo=UTC)

        totals: dict[tuple[date, _Group], _Parts] = {}

        for batch in _batched(metrics, MAX_QUERIES_PER_CALL):
            by_id = {f"m{i}": metric for i, metric in enumerate(batch)}
            queries = [
                {
                    "Id": query_id,
                    "MetricStat": {
                        "Metric": {
                            "Namespace": metric.namespace,
                            "MetricName": metric.metric_name,
                            "Dimensions": [
                                {"Name": name, "Value": value}
                                for name, value in metric.dimensions.items()
                            ],
                        },
                        "Period": DAY_SECONDS,
                        # Sum, not SampleCount: these are published as
                        # SampleCount-unit values whose *sum* over the period is
                        # the day's total. Average would report a per-invocation
                        # figure -- plausible-looking and 100x too small.
                        "Stat": "Sum",
                    },
                }
                for query_id, metric in by_id.items()
            ]

            token: str | None = None
            while True:
                payload: dict[str, object] = {
                    "MetricDataQueries": queries,
                    "StartTime": int(start.timestamp()),
                    "EndTime": int(end.timestamp()),
                    # Oldest first, so a paginated read stays in window order.
                    "ScanBy": "TimestampAscending",
                }
                if token:
                    payload["NextToken"] = token
                body = self._call(
                    http,
                    host_template=CLOUDWATCH_HOST,
                    signing_name=CLOUDWATCH_SIGNING_NAME,
                    path="/",
                    payload=payload,
                    target="GetMetricData",
                )

                for result in body.get("MetricDataResults") or []:
                    metric = by_id.get(result.get("Id") or "")
                    if metric is None:
                        continue
                    if result.get("StatusCode") == "InternalError":
                        # Returning what did arrive would be a short read that
                        # looks like a complete one.
                        raise retry.ConnectorError(
                            f"CloudWatch returned InternalError for {metric.metric_name} "
                            f"on {metric.agent_external_id}; the window is incomplete"
                        )
                    _accumulate(totals, metric, result)

                token = body.get("NextToken")
                if not token:
                    break

        for (day, group), parts in sorted(totals.items()):
            platform, agent_id, model, alias_id, operation = group
            dimensions = {"platform": platform, "region": self.region}
            # Only on the rows they mean something for; an empty alias on a
            # runtime row would read as an alias we failed to read.
            if alias_id:
                dimensions["agent_alias_id"] = alias_id
            if operation:
                dimensions["operation"] = operation

            yield UsageRecord(
                day=day,
                subject=_subject_for(agent_id, self.namespace),
                model=model,
                tokens=TokenCounts(**parts.tokens),
                # Bedrock has no seat that pre-pays for tokens, so this is never
                # SUBSCRIPTION -- but on-demand and provisioned throughput are
                # indistinguishable here, and they are METERED and COMMITTED
                # respectively. Guessing between them would label money that
                # already moved as money about to.
                billing_mode=BillingMode.UNKNOWN,
                # CloudWatch reports usage, never dollars. Leaving this None is
                # the honest answer; our figure is derived from the price table.
                cost_vendor_micros=None,
                quantities=parts.quantities,
                dimensions=dimensions,
            )


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------


#: What decides which row a data point lands in, minus the day.
_Group = tuple[str, str, str, str, str]


@dataclass(slots=True)
class _Parts:
    """The two halves of a row as they accumulate: tokens and billed quantities."""

    tokens: dict[str, int] = field(default_factory=dict)
    quantities: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _AgentMetric:
    """One CloudWatch series that this connector knows how to read.

    A series is either tokens or a billed quantity, never both -- CloudWatch
    publishes each as its own metric -- so exactly one of `token_field` and
    `quantity_unit` is set.
    """

    namespace: str
    metric_name: str
    dimensions: dict[str, str]
    platform: str
    agent_external_id: str
    token_field: str = ""
    quantity_unit: str = ""
    #: Micros of `quantity_unit` per 1.0 of whatever CloudWatch reports.
    quantity_micros_per_unit: int = 0
    model: str = ""
    agent_alias_id: str = ""
    operation: str = ""

    @property
    def group(self) -> _Group:
        return (
            self.platform,
            self.agent_external_id,
            self.model,
            self.agent_alias_id,
            self.operation,
        )


def _agent_subject_id(agent_id: str) -> str:
    """Namespaced because two Bedrock families mint ids independently.

    A Bedrock Agents id and a AgentCore runtime id are both opaque strings from
    the same account, and nothing guarantees they will not collide. A collision
    would merge two unrelated deployments into one subject, which is a wrong
    number that no error would ever announce.
    """
    return f"bedrock-agent:{agent_id}"


def _runtime_subject_id(runtime_id: str) -> str:
    return f"agentcore-runtime:{runtime_id}"


def _subject_for(agent_external_id: str, namespace: str):
    return AgentRef(external_id=agent_external_id).as_subject(namespace)


def _dimensions(metric: dict) -> dict[str, str]:
    return {d.get("Name") or "": d.get("Value") or "" for d in (metric.get("Dimensions") or [])}


def _parse_agent_metric(metric: dict) -> _AgentMetric | None:
    """A Bedrock Agents token series, keyed by agent alias and model."""
    name = metric.get("MetricName") or ""
    token_field = TOKEN_METRICS.get(name.lower())
    if token_field is None:
        return None

    dimensions = _dimensions(metric)
    agent_id, alias_id = _split_alias_arn(dimensions.get(AGENT_DIMENSION) or "")
    if not agent_id:
        return None

    return _AgentMetric(
        namespace=metric.get("Namespace") or AGENT_METRIC_NAMESPACE,
        metric_name=name,
        dimensions=dimensions,
        platform="bedrock-agents",
        agent_external_id=_agent_subject_id(agent_id),
        token_field=token_field,
        model=dimensions.get("ModelId") or "",
        agent_alias_id=alias_id,
        operation=dimensions.get("Operation") or "",
    )


def _parse_runtime_metric(metric: dict) -> _AgentMetric | None:
    """A AgentCore Runtime compute series, keyed by runtime ARN.

    Two things are refused here, and both would otherwise be silent:

      * a namespace that is not AgentCore's, because a customer is free to
        publish a metric of the same name into one of their own;
      * any dimension set other than exactly `Service` + `Resource`. AWS also
        publishes `Service, Resource, Name`, which is the *same* consumption
        broken out per endpoint. Taking both would double every runtime's
        compute, and the total would still look entirely plausible.
    """
    namespace = metric.get("Namespace") or ""
    if AGENTCORE_NAMESPACE_HINT not in namespace.lower():
        return None

    name = metric.get("MetricName") or ""
    spec = _COMPUTE_BY_LOWER.get(name.lower())
    if spec is None:
        return None
    unit, micros_per_unit = spec

    dimensions = _dimensions(metric)
    if set(dimensions) != {"Service", RUNTIME_DIMENSION}:
        return None

    runtime_id = _split_runtime_arn(dimensions.get(RUNTIME_DIMENSION) or "")
    if not runtime_id:
        return None

    return _AgentMetric(
        namespace=namespace,
        metric_name=name,
        dimensions=dimensions,
        platform="agentcore-runtime",
        agent_external_id=_runtime_subject_id(runtime_id),
        quantity_unit=unit,
        quantity_micros_per_unit=micros_per_unit,
    )


def _split_alias_arn(arn: str) -> tuple[str, str]:
    """`arn:aws:bedrock:<region>:<account>:agent-alias/<agentId>/<aliasId>`.

    The alias ARN is the only place the agent id appears in the metric, so the
    alternative to parsing it is an N+1 sweep of ListAgentAliases across every
    agent on every sync.
    """
    parts = arn.split(":", 5)
    if len(parts) != 6:
        return "", ""
    resource = parts[5].split("/")
    if len(resource) != 3 or resource[0] != "agent-alias":
        return "", ""
    return resource[1], resource[2]


def _split_runtime_arn(arn: str) -> str:
    """`arn:aws:bedrock-agentcore:<region>:<account>:runtime/<runtimeId>`.

    The `Resource` dimension is the runtime ARN, and the id inside it is what
    `ListAgentRuntimes` calls `agentRuntimeId` -- so parsing it here is what
    makes a compute row land on the same subject discovery already returned.
    """
    parts = arn.split(":", 5)
    if len(parts) != 6:
        return ""
    resource = parts[5].split("/")
    if len(resource) != 2 or resource[0] != "runtime":
        return ""
    return resource[1]


def _accumulate(
    totals: dict[tuple[date, _Group], _Parts],
    metric: _AgentMetric,
    result: dict,
) -> None:
    timestamps = result.get("Timestamps") or []
    values = result.get("Values") or []

    for stamp, value in zip(timestamps, values, strict=False):
        day = _to_day(stamp)
        if day is None:
            continue
        parts = totals.setdefault((day, metric.group), _Parts())
        if metric.token_field:
            # CloudWatch types every value as a double, even a count of tokens.
            parts.tokens[metric.token_field] = parts.tokens.get(metric.token_field, 0) + round(
                float(value)
            )
        else:
            # Scale and round once, at the end, so a month of hourly samples
            # cannot accumulate float drift into the billed quantity.
            parts.quantities[metric.quantity_unit] = parts.quantities.get(
                metric.quantity_unit, 0
            ) + round(float(value) * metric.quantity_micros_per_unit)


def _to_day(stamp: object) -> date | None:
    """CloudWatch's JSON protocol sends epoch seconds; be tolerant of ISO too."""
    if isinstance(stamp, int | float):
        return datetime.fromtimestamp(float(stamp), UTC).date()
    if isinstance(stamp, str):
        try:
            return datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(UTC).date()
        except ValueError:
            return None
    return None


def _batched(items: list[_AgentMetric], size: int) -> Iterator[list[_AgentMetric]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _post(http: httpx.Client, url: str, **kwargs) -> httpx.Response:
    """POST with the same backoff `connectors.retry` gives GET.

    `retry` only exposes `get`, and every AWS operation here is a POST. Reusing
    its status set and its jittered sleep keeps one backoff policy in the
    codebase rather than two that drift.
    """
    last: Exception | None = None

    for attempt in range(retry.MAX_ATTEMPTS):
        try:
            response = http.post(url, **kwargs)
        except httpx.TransportError as exc:
            last = exc
        else:
            if response.status_code not in retry.RETRY_STATUS:
                return response
            last = httpx.HTTPStatusError(
                f"{response.status_code} from {url}", request=response.request, response=response
            )
            if attempt == retry.MAX_ATTEMPTS - 1:
                break
            retry._sleep(attempt, response.headers.get("retry-after"))
            continue

        if attempt == retry.MAX_ATTEMPTS - 1:
            break
        retry._sleep(attempt, None)

    raise retry.ConnectorError(
        f"{url} failed after {retry.MAX_ATTEMPTS} attempts: {last}"
    ) from last
