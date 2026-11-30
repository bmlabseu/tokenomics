"""The two managed-agent providers, against mock transports. No network here.

Fixtures are the shapes AWS and Google actually document -- the AgentCore
`agentRuntimes` list, the CloudWatch `MetricDataResults` envelope, a Cloud
Monitoring `timeSeries` page with its int64-as-string points. What is pinned is
mostly what these connectors refuse to do: claim a capability the vendor does not
have, turn an unreadable window into a zero, or file a deployed agent as a
person.

The SigV4 tests run the two published AWS vectors. A hand-rolled signer is the
one part of this that cannot be checked by reading it.
"""

from __future__ import annotations

import functools
import json
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from connectors.base import Capability, SubjectKind, Window
from connectors.providers.bedrock import (
    AwsCredentials,
    BedrockProvider,
    _split_alias_arn,
    sigv4_headers,
)
from connectors.providers.vertex import (
    ServiceAccountKey,
    VertexProvider,
    _point_day,
    _point_value,
    signed_assertion,
)
from connectors.retry import ConnectorError

# ---------------------------------------------------------------------------
# SigV4, against AWS's own published vectors
# ---------------------------------------------------------------------------

# From the aws-sig-v4-test-suite `get-vanilla` case.
VANILLA_KEY = AwsCredentials(
    access_key_id="AKIDEXAMPLE",
    secret_access_key="wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY",
)
VANILLA_AUTHZ = (
    "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20150830/us-east-1/service/aws4_request, "
    "SignedHeaders=host;x-amz-date, "
    "Signature=5fa00fa31553b73ebf1942676e86291e8372ff2a2260956d9b8aae1d763fbf31"
)

# From the S3 "Example: GET Object" signature walkthrough. A different secret
# (note `/bPx`, not `+bPx`) and a real header set, so it exercises header
# sorting and a caller-supplied header rather than just the two mandatory ones.
S3_KEY = AwsCredentials(
    access_key_id="AKIAIOSFODNN7EXAMPLE",
    secret_access_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
)
S3_SIGNATURE = "f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"


def test_sigv4_matches_the_get_vanilla_vector():
    headers = sigv4_headers(
        VANILLA_KEY,
        method="GET",
        host="example.amazonaws.com",
        path="/",
        service="service",
        region="us-east-1",
        now=datetime(2015, 8, 30, 12, 36, tzinfo=UTC),
    )
    assert headers["authorization"] == VANILLA_AUTHZ


def test_sigv4_matches_the_s3_get_object_vector():
    """Header sorting and a non-empty SignedHeaders list, both of which the
    vanilla vector cannot catch."""
    headers = sigv4_headers(
        S3_KEY,
        method="GET",
        host="examplebucket.s3.amazonaws.com",
        path="/test.txt",
        headers={
            "Range": "bytes=0-9",
            "x-amz-content-sha256": (
                "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
            ),
        },
        service="s3",
        region="us-east-1",
        now=datetime(2013, 5, 24, tzinfo=UTC),
    )
    assert f"Signature={S3_SIGNATURE}" in headers["authorization"]
    assert "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date" in headers["authorization"]


def test_sigv4_does_not_send_host_twice():
    """httpx sets Host itself; returning it would put two on the wire."""
    headers = sigv4_headers(
        VANILLA_KEY, method="GET", host="example.amazonaws.com", path="/", service="s", region="r"
    )
    assert "host" not in headers


def test_a_session_token_is_signed_not_merely_attached():
    """Some services reject a token added after the signature was computed."""
    creds = AwsCredentials("AKID", "secret", session_token="FQoGZXIvYXdzEXAMPLE")
    headers = sigv4_headers(
        creds, method="GET", host="example.amazonaws.com", path="/", service="s", region="r"
    )
    assert headers["x-amz-security-token"] == "FQoGZXIvYXdzEXAMPLE"
    assert "x-amz-security-token" in headers["authorization"]


def test_an_empty_body_hashes_as_the_empty_string():
    """ListAgentRuntimes is a POST with no body at all. Signing `{}` instead
    yields SignatureDoesNotMatch, which reads like a bad credential."""
    empty = sigv4_headers(
        VANILLA_KEY,
        method="POST",
        host="example.amazonaws.com",
        path="/runtimes/",
        query="maxResults=100",
        body=b"",
        service="s",
        region="r",
        now=datetime(2015, 8, 30, 12, 36, tzinfo=UTC),
    )
    braces = sigv4_headers(
        VANILLA_KEY,
        method="POST",
        host="example.amazonaws.com",
        path="/runtimes/",
        query="maxResults=100",
        body=b"{}",
        service="s",
        region="r",
        now=datetime(2015, 8, 30, 12, 36, tzinfo=UTC),
    )
    assert empty["authorization"] != braces["authorization"]


# ---------------------------------------------------------------------------
# Mock transport
# ---------------------------------------------------------------------------


class Router:
    """Answers by URL and, for AWS, by X-Amz-Target. Records every request."""

    def __init__(self, routes: dict[str, object]):
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        target = request.headers.get("x-amz-target", "").rsplit(".", 1)[-1]
        for key in (target, str(request.url.path), str(request.url).split("?")[0]):
            if key and key in self.routes:
                body = self.routes[key]
                if callable(body):
                    body = body(request)
                return httpx.Response(200, json=body, request=request)
        return httpx.Response(404, json={"message": "no route"}, request=request)

    def sent_to(self, key: str) -> list[httpx.Request]:
        return [
            r
            for r in self.requests
            if key in str(r.url) or key in r.headers.get("x-amz-target", "")
        ]


@pytest.fixture(autouse=True)
def _no_sleeping(monkeypatch):
    monkeypatch.setattr("connectors.retry._sleep", lambda *a, **k: None)


@pytest.fixture
def transport(monkeypatch):
    def _install(routes: dict[str, object]) -> Router:
        router = Router(routes)
        monkeypatch.setattr(
            httpx,
            "Client",
            functools.partial(httpx.Client, transport=httpx.MockTransport(router), timeout=5.0),
        )
        return router

    return _install


# ---------------------------------------------------------------------------
# Bedrock fixtures
# ---------------------------------------------------------------------------

ALIAS_ARN = "arn:aws:bedrock:us-east-1:123456789012:agent-alias/AGENT12345/TSTALIASID"
MODEL = "anthropic.claude-sonnet-4-20250514-v1:0"

LIST_AGENTS = {
    "agentSummaries": [
        {
            "agentId": "AGENT12345",
            "agentName": "invoice-triage",
            "agentStatus": "PREPARED",
            "description": "Triages inbound invoices",
            "latestAgentVersion": "3",
            "updatedAt": "2026-08-16T09:12:41.000Z",
        }
    ]
}

LIST_AGENT_RUNTIMES = {
    "agentRuntimes": [
        {
            "agentRuntimeArn": (
                "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/support_bot-9SxTgQ"
            ),
            "agentRuntimeId": "support_bot-9SxTgQ",
            "agentRuntimeName": "support_bot",
            "agentRuntimeVersion": "1",
            "description": "Customer support agent",
            "lastUpdatedAt": "2026-08-15T18:02:00.000Z",
            "status": "READY",
        }
    ]
}


def _metric(name: str) -> dict:
    return {
        "Namespace": "AWS/Bedrock/Agents",
        "MetricName": name,
        "Dimensions": [
            {"Name": "Operation", "Value": "InvokeAgent"},
            {"Name": "AgentAliasArn", "Value": ALIAS_ARN},
            {"Name": "ModelId", "Value": MODEL},
        ],
    }


# The AWS user guide prints the output metric with a lowercase `o` in one table
# and an uppercase `O` in another, so the connector must match either.
LIST_METRICS = {"Metrics": [_metric("InputTokenCount"), _metric("outputTokenCount")]}

DAY = date(2026, 8, 17)
DAY_EPOCH = datetime.combine(DAY, datetime.min.time(), tzinfo=UTC).timestamp()

GET_METRIC_DATA = {
    "Messages": [],
    "MetricDataResults": [
        {
            "Id": "m0",
            "Label": "InputTokenCount",
            "StatusCode": "Complete",
            "Timestamps": [DAY_EPOCH],
            "Values": [45230.0],
        },
        {
            "Id": "m1",
            "Label": "outputTokenCount",
            "StatusCode": "Complete",
            "Timestamps": [DAY_EPOCH],
            "Values": [12450.0],
        },
    ],
}

BEDROCK_ROUTES = {
    "/agents/": LIST_AGENTS,
    "/runtimes/": LIST_AGENT_RUNTIMES,
    "ListMetrics": LIST_METRICS,
    "GetMetricData": GET_METRIC_DATA,
}


def _bedrock() -> BedrockProvider:
    return BedrockProvider(AwsCredentials("AKID", "secret"), region="us-east-1")


# ---------------------------------------------------------------------------
# Bedrock: discovery
# ---------------------------------------------------------------------------


def test_bedrock_discovers_both_agent_families(transport):
    transport(BEDROCK_ROUTES)
    agents = list(_bedrock().discover())

    assert [a.display_name for a in agents] == ["invoice-triage", "support_bot"]
    assert [a.placement["platform"] for a in agents] == ["bedrock-agents", "agentcore-runtime"]


def test_a_deployed_agent_is_an_agent_subject_never_a_person(transport):
    """An agent is a declared deployment, not personal data. See
    docs/subject-model.md -- the two have different retention clocks."""
    transport(BEDROCK_ROUTES)
    for agent in _bedrock().discover():
        subject = agent.as_subject(BedrockProvider.namespace)
        assert subject.kind is SubjectKind.AGENT
        assert subject.namespace == "aws_bedrock"


def test_agent_ids_are_namespaced_per_family(transport):
    """Two Bedrock families mint ids independently; a collision would silently
    merge two unrelated deployments into one subject."""
    transport(BEDROCK_ROUTES)
    ids = [a.external_id for a in _bedrock().discover()]
    assert ids == ["bedrock-agent:AGENT12345", "agentcore-runtime:support_bot-9SxTgQ"]


def test_agentcore_can_be_left_out_where_it_does_not_exist(transport):
    transport(BEDROCK_ROUTES)
    provider = BedrockProvider(
        AwsCredentials("AKID", "secret"), region="us-east-1", include_agentcore=False
    )
    assert [a.external_id for a in provider.discover()] == ["bedrock-agent:AGENT12345"]


def test_a_region_without_agentcore_is_an_absence_not_a_failure(transport):
    """404 means the service is not offered here. Anything else -- AccessDenied
    above all -- must raise rather than drop a family off the roster."""
    router = transport({"/agents/": LIST_AGENTS})  # /runtimes/ answers 404
    agents = list(_bedrock().discover())
    assert [a.external_id for a in agents] == ["bedrock-agent:AGENT12345"]
    assert router.sent_to("/runtimes/")


def test_listagentruntimes_is_signed_with_no_body(transport):
    """It takes query-string parameters and no request body, so the payload hash
    has to be the hash of the empty string."""
    router = transport(BEDROCK_ROUTES)
    list(_bedrock().discover())

    request = router.sent_to("/runtimes/")[0]
    assert request.content == b""
    assert "content-type" not in request.headers or not request.headers.get("content-type")
    assert "maxResults=100" in str(request.url)


# ---------------------------------------------------------------------------
# Bedrock: usage
# ---------------------------------------------------------------------------


def test_bedrock_fetch_produces_per_agent_per_model_tokens(transport):
    transport(BEDROCK_ROUTES)
    records = list(_bedrock().fetch(Window(DAY, DAY)))

    assert len(records) == 1
    record = records[0]
    assert record.day == DAY
    assert record.subject.kind is SubjectKind.AGENT
    assert record.subject.external_id == "bedrock-agent:AGENT12345"
    assert record.model == MODEL
    assert record.tokens.input == 45230
    assert record.tokens.output == 12450
    assert record.dimensions["agent_alias_id"] == "TSTALIASID"


def test_cloudwatch_reports_tokens_and_never_dollars(transport):
    """Invariant 5: the displayed figure is derived from our own price table.
    CloudWatch has no cost to offer, and inventing one would be worse."""
    transport(BEDROCK_ROUTES)
    assert all(r.cost_vendor_micros is None for r in _bedrock().fetch(Window(DAY, DAY)))


def test_the_output_metric_is_matched_whatever_aws_capitalised_it(transport):
    """A wrong-case metric name returns no data and no error -- an agent that
    only ever consumed input tokens."""
    transport(BEDROCK_ROUTES | {"ListMetrics": {"Metrics": [_metric("OutputTokenCount")]}})
    records = list(_bedrock().fetch(Window(DAY, DAY)))
    # One series, so it is issued as query m0 and takes m0's value. What matters
    # is that the uppercase spelling was recognised as an output metric at all:
    # unrecognised, it would have been skipped and there would be no row.
    assert len(records) == 1
    assert records[0].tokens.output == 45230
    assert records[0].tokens.input == 0


def test_agentcore_runtimes_never_produce_usage_rows(transport):
    """AgentCore vends CPU-hours and GB-hours, not tokens. A zero row for one
    would read as 'this agent cost nothing' rather than 'we cannot see this'."""
    transport(BEDROCK_ROUTES)
    provider = _bedrock()
    runtimes = [a for a in provider.discover() if a.external_id.startswith("agentcore")]
    assert runtimes, "the fixture should still discover a runtime"

    # Asked for explicitly: nothing.
    assert list(provider.fetch(Window(DAY, DAY), agents=runtimes)) == []
    # And never smuggled into an unfiltered pull either.
    subjects = {r.subject.external_id for r in provider.fetch(Window(DAY, DAY))}
    assert not any(s.startswith("agentcore") for s in subjects)


def test_fetch_can_be_narrowed_to_named_agents(transport):
    transport(BEDROCK_ROUTES)
    provider = _bedrock()
    wanted = [a for a in provider.discover() if a.external_id == "bedrock-agent:AGENT12345"]
    assert len(list(provider.fetch(Window(DAY, DAY), agents=wanted))) == 1


def test_an_internal_error_is_never_returned_as_partial_data(transport):
    """A short read that looks like a complete one is a spend drop nobody
    notices."""
    broken = {
        "MetricDataResults": [
            {"Id": "m0", "StatusCode": "InternalError", "Timestamps": [], "Values": []}
        ]
    }
    transport(BEDROCK_ROUTES | {"GetMetricData": broken})
    with pytest.raises(ConnectorError):
        list(_bedrock().fetch(Window(DAY, DAY)))


def test_metrics_are_only_read_where_the_agent_dimension_exists(transport):
    """Filtering on the dimension name keeps the enumeration to the series that
    actually carry per-agent granularity."""
    router = transport(BEDROCK_ROUTES)
    list(_bedrock().fetch(Window(DAY, DAY)))

    payload = json.loads(router.sent_to("ListMetrics")[0].content)
    assert payload["Namespace"] == "AWS/Bedrock/Agents"
    assert payload["Dimensions"] == [{"Name": "AgentAliasArn"}]


def test_a_day_is_summed_not_averaged(transport):
    """ALIGN/Stat Average would report per-invocation tokens: a plausible number
    that is orders of magnitude too small."""
    router = transport(BEDROCK_ROUTES)
    list(_bedrock().fetch(Window(DAY, DAY)))

    payload = json.loads(router.sent_to("GetMetricData")[0].content)
    stat = payload["MetricDataQueries"][0]["MetricStat"]
    assert stat["Stat"] == "Sum"
    assert stat["Period"] == 86_400


def test_the_last_day_of_a_window_is_actually_requested(transport):
    """EndTime is exclusive, so a naive range drops the final day."""
    router = transport(BEDROCK_ROUTES)
    list(_bedrock().fetch(Window(DAY, DAY)))

    payload = json.loads(router.sent_to("GetMetricData")[0].content)
    span = payload["EndTime"] - payload["StartTime"]
    assert span == 86_400


@pytest.mark.parametrize(
    ("arn", "expected"),
    [
        (ALIAS_ARN, ("AGENT12345", "TSTALIASID")),
        ("arn:aws:bedrock:us-east-1:123456789012:agent/AGENT12345", ("", "")),
        ("not-an-arn", ("", "")),
        ("", ("", "")),
    ],
)
def test_alias_arns_are_parsed_or_refused(arn, expected):
    assert _split_alias_arn(arn) == expected


def test_bedrock_claims_only_what_aws_can_answer():
    provider = _bedrock()
    assert provider.supports(Capability.PER_SUBJECT_USAGE)
    assert provider.supports(Capability.PER_MODEL)
    # Cost Explorer has no agent dimension and no agent cost allocation tag.
    assert not provider.supports(Capability.PER_SUBJECT_COST)
    # Nothing distinguishes on-demand from provisioned throughput.
    assert not provider.supports(Capability.BILLING_MODE)
    assert not provider.supports(Capability.TOOL_OUTCOMES)


def test_bedrock_windows_stay_inside_the_getmetricdata_datapoint_budget():
    """500 batched queries against 100,800 data points is 201 days."""
    assert BedrockProvider.max_window_days == 201
    chunks = list(_bedrock().windows(Window(date(2026, 1, 1), date(2026, 12, 31))))
    assert all((c.end - c.start).days < 201 for c in chunks)
    assert chunks[0].start == date(2026, 1, 1)
    assert chunks[-1].end == date(2026, 12, 31)


def test_bedrock_probe_separates_no_spend_from_no_permission(transport):
    """An agent roster with no metrics behind it is a mute agent, not a quiet
    month, and an admin needs to be told which."""
    transport(BEDROCK_ROUTES | {"ListMetrics": {"Metrics": []}})
    result = _bedrock().probe()
    assert result.ok
    assert result.detail == {"region": "us-east-1", "agents": "1", "reporting_metrics": "0"}
    assert "past two weeks" in result.hint


def test_bedrock_probe_reports_a_rejected_credential(transport, monkeypatch):
    def deny(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"message": "AccessDenied"}, request=request)

    monkeypatch.setattr(
        httpx,
        "Client",
        functools.partial(httpx.Client, transport=httpx.MockTransport(deny), timeout=5.0),
    )
    result = _bedrock().probe()
    assert not result.ok
    assert "bedrock:ListAgents" in result.hint


# ---------------------------------------------------------------------------
# Vertex fixtures
# ---------------------------------------------------------------------------

PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PRIVATE_PEM = PRIVATE_KEY.private_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PrivateFormat.PKCS8,
    encryption_algorithm=serialization.NoEncryption(),
).decode()

SERVICE_ACCOUNT_JSON = json.dumps(
    {
        "type": "service_account",
        "project_id": "acme-analytics",
        "private_key_id": "9f8c1e2d",
        "private_key": PRIVATE_PEM,
        "client_email": "tokenomics-connector@acme-analytics.iam.gserviceaccount.com",
        "token_uri": "https://oauth2.googleapis.com/token",
    }
)

ENGINE_NAME = "projects/acme-analytics/locations/us-central1/reasoningEngines/4503599627370496"

LIST_REASONING_ENGINES = {
    "reasoningEngines": [
        {
            "name": ENGINE_NAME,
            "displayName": "claims-assistant",
            "description": "Answers claims questions",
            "createTime": "2026-06-02T11:41:07.117Z",
            "updateTime": "2026-08-14T08:22:19.404Z",
            "etag": "AMEw9yPl0-8",
            "spec": {
                "agentFramework": "google-adk",
                "packageSpec": {"pythonVersion": "3.12"},
                "classMethods": [{"name": "query", "api_mode": ""}],
            },
        }
    ]
}

TIME_SERIES = {
    "timeSeries": [
        {
            "metric": {
                "type": (
                    "aiplatform.googleapis.com/reasoning_engine/memory_bank/"
                    "generate_memories_token_count"
                ),
                "labels": {"type": "input"},
            },
            "resource": {
                "type": "aiplatform.googleapis.com/ReasoningEngine",
                "labels": {
                    "resource_container": "acme-analytics",
                    "location": "us-central1",
                    "reasoning_engine_id": "4503599627370496",
                },
            },
            "metricKind": "DELTA",
            "valueType": "INT64",
            "points": [
                {
                    "interval": {
                        "startTime": "2026-08-17T00:00:00Z",
                        "endTime": "2026-08-18T00:00:00Z",
                    },
                    "value": {"int64Value": "8412"},
                }
            ],
        },
        {
            "metric": {
                "type": (
                    "aiplatform.googleapis.com/reasoning_engine/memory_bank/"
                    "generate_memories_token_count"
                ),
                "labels": {"type": "output"},
            },
            "resource": {
                "type": "aiplatform.googleapis.com/ReasoningEngine",
                "labels": {
                    "resource_container": "acme-analytics",
                    "location": "us-central1",
                    "reasoning_engine_id": "4503599627370496",
                },
            },
            "metricKind": "DELTA",
            "valueType": "INT64",
            "points": [
                {
                    "interval": {
                        "startTime": "2026-08-17T00:00:00Z",
                        "endTime": "2026-08-18T00:00:00Z",
                    },
                    "value": {"int64Value": "1190"},
                }
            ],
        },
    ],
    "unit": "1",
}

TOKEN_RESPONSE = {"access_token": "ya29.c.EXAMPLE", "expires_in": 3599, "token_type": "Bearer"}

VERTEX_ROUTES = {
    "https://oauth2.googleapis.com/token": TOKEN_RESPONSE,
    "/v1/projects/acme-analytics/locations/us-central1/reasoningEngines": (LIST_REASONING_ENGINES),
    "/v3/projects/acme-analytics/timeSeries": TIME_SERIES,
}


def _vertex() -> VertexProvider:
    return VertexProvider(ServiceAccountKey.from_json(SERVICE_ACCOUNT_JSON), location="us-central1")


# ---------------------------------------------------------------------------
# Vertex: auth
# ---------------------------------------------------------------------------


def test_the_assertion_is_a_verifiable_rs256_jwt():
    assertion = signed_assertion(
        ServiceAccountKey.from_json(SERVICE_ACCOUNT_JSON), now=1_780_000_000
    )
    header_b64, claims_b64, signature_b64 = assertion.split(".")

    def _decode(part: str) -> dict:
        import base64

        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))

    assert _decode(header_b64) == {"alg": "RS256", "typ": "JWT", "kid": "9f8c1e2d"}
    claims = _decode(claims_b64)
    assert claims["iss"] == "tokenomics-connector@acme-analytics.iam.gserviceaccount.com"
    assert claims["aud"] == "https://oauth2.googleapis.com/token"
    # Google caps an assertion at one hour past `iat`.
    assert claims["exp"] - claims["iat"] == 3600

    import base64 as b64

    signature = b64.urlsafe_b64decode(signature_b64 + "=" * (-len(signature_b64) % 4))
    PRIVATE_KEY.public_key().verify(
        signature,
        f"{header_b64}.{claims_b64}".encode(),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )


def test_the_wrong_kind_of_google_credential_is_named_not_just_rejected():
    """A bare False sends an admin to a support queue."""
    with pytest.raises(Exception, match="client_email"):
        ServiceAccountKey.from_json(json.dumps({"type": "authorized_user"}))
    with pytest.raises(Exception, match="not valid JSON"):
        ServiceAccountKey.from_json("AIzaSyNotAServiceAccountKey")


def test_the_access_token_is_minted_once_and_reused(transport):
    router = transport(VERTEX_ROUTES)
    provider = _vertex()
    list(provider.discover())
    list(provider.fetch(Window(DAY, DAY)))

    assert len(router.sent_to("oauth2.googleapis.com")) == 1


# ---------------------------------------------------------------------------
# Vertex: discovery and usage
# ---------------------------------------------------------------------------


def test_vertex_discovers_agent_engine_deployments(transport):
    transport(VERTEX_ROUTES)
    agents = list(_vertex().discover())

    assert len(agents) == 1
    agent = agents[0]
    assert agent.display_name == "claims-assistant"
    assert agent.placement["framework"] == "google-adk"
    assert agent.placement["resource_name"] == ENGINE_NAME
    assert agent.as_subject(VertexProvider.namespace).kind is SubjectKind.AGENT


def test_an_engine_id_is_qualified_by_project_and_location(transport):
    """A numeric engine id is only unique inside its project; a tenant with two
    projects would otherwise merge two deployments into one subject."""
    transport(VERTEX_ROUTES)
    agent = next(iter(_vertex().discover()))
    assert agent.external_id == "acme-analytics/us-central1/4503599627370496"


def test_vertex_fetch_splits_input_and_output_tokens(transport):
    transport(VERTEX_ROUTES)
    records = list(_vertex().fetch(Window(DAY, DAY)))

    assert len(records) == 2
    by_kind = {("input" if r.tokens.input else "output"): r for r in records}
    assert by_kind["input"].tokens.input == 8412
    assert by_kind["output"].tokens.output == 1190
    assert all(r.day == DAY for r in records)
    assert all(r.subject.kind is SubjectKind.AGENT for r in records)


def test_every_vertex_row_says_the_tokens_are_memory_banks(transport):
    """These are not the agent's reasoning tokens. The row has to carry that
    wherever it lands, or it reads as the agent's model spend."""
    transport(VERTEX_ROUTES)
    for record in _vertex().fetch(Window(DAY, DAY)):
        assert record.dimensions["component"] == "memory_bank"
        # The metric carries no model label; naming a Gemini model would be a
        # guess wearing a fact's clothes.
        assert record.model == ""
        assert record.cost_vendor_micros is None


def test_unreachable_regions_are_a_failure_not_a_smaller_number(transport):
    """Cloud Monitoring says outright that the answer is incomplete. Returning
    the rest would be a short read indistinguishable from a complete one."""
    transport(
        VERTEX_ROUTES
        | {"/v3/projects/acme-analytics/timeSeries": TIME_SERIES | {"unreachable": ["us-east4"]}}
    )
    with pytest.raises(ConnectorError, match="incomplete"):
        list(_vertex().fetch(Window(DAY, DAY)))


def test_query_errors_are_a_failure_too(transport):
    transport(
        VERTEX_ROUTES
        | {
            "/v3/projects/acme-analytics/timeSeries": TIME_SERIES
            | {"executionErrors": [{"code": 4, "message": "deadline exceeded"}]}
        }
    )
    with pytest.raises(ConnectorError):
        list(_vertex().fetch(Window(DAY, DAY)))


def test_a_day_is_summed_over_the_alignment_period(transport):
    """ALIGN_MEAN on a DELTA metric returns a per-sample average, not the day."""
    router = transport(VERTEX_ROUTES)
    list(_vertex().fetch(Window(DAY, DAY)))

    params = router.sent_to("timeSeries")[0].url.params
    assert params["aggregation.perSeriesAligner"] == "ALIGN_SUM"
    assert params["aggregation.alignmentPeriod"] == "86400s"
    # No cross-series reduction: it would collapse the labels carrying the agent
    # id and the input/output split.
    assert "aggregation.crossSeriesReducer" not in params
    assert params["interval.startTime"] == "2026-08-17T00:00:00Z"
    assert params["interval.endTime"] == "2026-08-18T00:00:00Z"


def test_vertex_fetch_can_be_narrowed_to_named_agents(transport):
    transport(VERTEX_ROUTES)
    provider = _vertex()
    assert list(provider.fetch(Window(DAY, DAY), agents=[])) == []
    assert len(list(provider.fetch(Window(DAY, DAY), agents=list(provider.discover())))) == 2


def test_an_unknown_token_type_is_dropped_rather_than_folded_into_input(transport):
    """A kind Google adds later, counted as input, would move a number nobody
    asked to move."""
    odd = {
        "timeSeries": [
            TIME_SERIES["timeSeries"][0] | {"metric": {"type": "x", "labels": {"type": "thinking"}}}
        ]
    }
    transport(VERTEX_ROUTES | {"/v3/projects/acme-analytics/timeSeries": odd})
    assert list(_vertex().fetch(Window(DAY, DAY))) == []


def test_int64_points_arrive_as_strings():
    """Protobuf's JSON mapping, not a quirk. int() on the dict would raise."""
    assert _point_value({"int64Value": "8412"}) == 8412
    assert _point_value({"doubleValue": 8412.4}) == 8412
    assert _point_value({}) is None


def test_an_aligned_bucket_is_labelled_by_where_it_starts():
    """endTime would file every day's usage under the following day."""
    interval = {"startTime": "2026-08-17T00:00:00Z", "endTime": "2026-08-18T00:00:00Z"}
    assert _point_day(interval) == date(2026, 8, 17)
    # Some points carry only an end time; fall back rather than drop the row.
    assert _point_day({"endTime": "2026-08-18T00:00:00Z"}) == date(2026, 8, 17)
    assert _point_day({}) is None


def test_vertex_claims_only_what_google_can_answer():
    provider = _vertex()
    assert provider.supports(Capability.PER_SUBJECT_USAGE)
    # No ReasoningEngine metric carries a model label, and publisher token counts
    # live on a resource with no reasoning_engine_id. The join does not exist.
    assert not provider.supports(Capability.PER_MODEL)
    # Per-resource cost is only in the BigQuery billing export.
    assert not provider.supports(Capability.PER_SUBJECT_COST)
    assert not provider.supports(Capability.BILLING_MODE)


def test_vertex_windows_stop_at_the_six_week_retention_wall():
    """Cloud Monitoring keeps Google Cloud service metrics for six weeks; older
    windows come back empty rather than erroring."""
    assert VertexProvider.max_window_days == 42
    chunks = list(_vertex().windows(Window(DAY - timedelta(days=100), DAY)))
    assert all((c.end - c.start).days < 42 for c in chunks)


def test_vertex_probe_points_at_the_region_when_nothing_is_deployed(transport):
    """Agent Engine is regional, and the usual cause of an empty roster is a
    connector pointed at the wrong location."""
    transport(
        VERTEX_ROUTES | {"/v1/projects/acme-analytics/locations/us-central1/reasoningEngines": {}}
    )
    result = _vertex().probe()
    assert result.ok
    assert "regional" in result.hint


def test_vertex_probe_names_the_roles_a_rejected_key_is_missing(transport, monkeypatch):
    def deny(request: httpx.Request) -> httpx.Response:
        if "oauth2" in str(request.url):
            return httpx.Response(200, json=TOKEN_RESPONSE, request=request)
        return httpx.Response(403, json={"error": {"message": "denied"}}, request=request)

    monkeypatch.setattr(
        httpx,
        "Client",
        functools.partial(httpx.Client, transport=httpx.MockTransport(deny), timeout=5.0),
    )
    result = _vertex().probe()
    assert not result.ok
    assert "roles/monitoring.viewer" in result.hint


def test_a_bad_service_account_key_is_reported_not_retried(transport, monkeypatch):
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": "invalid_grant", "error_description": "Invalid JWT Signature."},
            request=request,
        )

    monkeypatch.setattr(
        httpx,
        "Client",
        functools.partial(httpx.Client, transport=httpx.MockTransport(refuse), timeout=5.0),
    )
    result = _vertex().probe()
    assert not result.ok
    assert "Invalid JWT Signature." in result.hint
