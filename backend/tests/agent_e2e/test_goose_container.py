"""Container end-to-end test for Goose.

Runs the real, published Goose CLI (block/goose) in Docker against a fake
OpenAI-compatible LLM (`fake_llm.py`) and a fake Tokenomics backend (`capture.py`),
then replays whatever it actually sent through the real receiver and hook
endpoint.

Goose's per-request usage lives on an OTLP trace span, decoded by
`otlp/dialects/goose.py` since span decoding shipped. What this test pins:

  * the hook plugin (`onboarding.agent_configs.goose_hooks` +
    `GOOSE_PLUGIN_MANIFEST`, the same functions the onboarding descriptor
    renders) actually fires against the real binary and produces correct
    session/git attribution -- Goose's `working_dir` field really does need
    the rename `cc_context.normalize_payload` gives it;
  * the real export genuinely carries the shape documented in
    `onboarding/agents/goose.py`'s module docstring -- a
    `stream_response_from_provider` span with `gen_ai.usage.*` attributes --
    decoded here with the same OTLP protobuf types the receiver uses, not
    assumed from source reading;
  * the receiver now decodes that span through the dialect seam
    (`otlp/dialects/goose.py`): replaying the captured export through the real
    `/v1/traces` endpoint lands `goose.api_request` facts with the reported
    tokens and a cost derived from Tokenomics's own openai price book -- the span is
    the billing signal, and this is the assertion that keeps it billed.

Needs Docker. See `conftest.py`'s module docstring for how `agent_container`
is kept out of a default `make test` run.
"""

from __future__ import annotations

import json

import pytest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from onboarding.agent_configs import GOOSE_PLUGIN_MANIFEST, goose_hooks
from tests import test_analytics_clickhouse as _ch_harness
from tests.agent_e2e.capture import SESSION_CONTEXT_PATH, TRACES_PATH
from tests.agent_e2e.conftest import replay, run_agent
from tests.agent_e2e.fake_responses import MARKER, PROMPT, FakeResponses

ch_conn = _ch_harness.ch_conn
ch_server = _ch_harness.ch_server
ch = _ch_harness.ch

# Same reasoning as every other container test: /v1/logs resolves the ingest
# key on a thread-pool thread that a rollback-wrapped transaction's
# uncommitted rows are invisible to.
pytestmark = [
    pytest.mark.clickhouse,
    pytest.mark.agent_container,
    pytest.mark.django_db(transaction=True),
]

# A model the openai price book carries: Goose stamps provider "openai" on
# its usage spans, and the e2e must prove a non-zero derived cost.
GOOSE_MODEL_ID = "gpt-5.5"

TOOL_NAME = "developer__write"
TOOL_ARGUMENTS = {"path": "/work/notes.txt", "content": f"{MARKER}\n"}

INSTALL_DIR = "/opt/tokenomics"
HOOK_PATH = f"{INSTALL_DIR}/hooks/cc_context.py"


def test_goose_end_to_end(
    goose_image, workspace, ingest_key, agent_dir, host_alias, capture, ch, seeded_prices
):
    tenant, raw_key = ingest_key
    llm = FakeResponses(TOOL_ARGUMENTS, tool_name=TOOL_NAME, model=GOOSE_MODEL_ID)
    try:
        goose_home = workspace.parent / "goosehome"
        plugin_dir = goose_home / ".agents" / "plugins" / "tokenomics"
        (plugin_dir / "hooks").mkdir(parents=True)
        (plugin_dir / "plugin.json").write_text(json.dumps(GOOSE_PLUGIN_MANIFEST) + "\n")
        (plugin_dir / "hooks" / "hooks.json").write_text(json.dumps(goose_hooks(HOOK_PATH)) + "\n")

        env = {
            "HOME": "/home/agent",
            "GOOSE_PROVIDER": "openai",
            "GOOSE_MODEL": GOOSE_MODEL_ID,
            "OPENAI_HOST": f"http://{host_alias}:{llm.port}",
            "OPENAI_API_KEY": "x",
            "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://{host_alias}:{capture.port}",
            "OTEL_TRACES_EXPORTER": "otlp",
            "OTEL_LOGS_EXPORTER": "otlp",
            "OTEL_METRICS_EXPORTER": "otlp",
            "TOKENOMICS_ENDPOINT": f"http://{host_alias}:{capture.port}",
            "TOKENOMICS_TOKEN": raw_key,
            "TOKENOMICS_STATE_DIR": "/tmp/tokenomics-state",
            "TOKENOMICS_LINE_ATTRIBUTION": "1",
            "GIT_AUTHOR_NAME": "Tokenomics E2E",
            "GIT_AUTHOR_EMAIL": "tokenomics-e2e@example.test",
            "GIT_COMMITTER_NAME": "Tokenomics E2E",
            "GIT_COMMITTER_EMAIL": "tokenomics-e2e@example.test",
        }
        mounts = [
            (str(agent_dir), INSTALL_DIR, "ro"),
            (str(workspace), "/work", "rw"),
            (str(goose_home), "/home/agent", "rw"),
        ]
        command = (
            f'goose run --no-session -t "please write notes.txt"; '
            f"sleep 2; python3 {HOOK_PATH} --flush; sleep 1"
        )
        logs = run_agent(goose_image, command, env, mounts, timeout=180)

        assert len(llm.requests) == 2, logs
        assert (workspace / "notes.txt").read_text().strip() == MARKER, logs

        # --- hooks: real git/session attribution, verified against the real binary ---
        replay(capture, tenant, raw_key, ch)
        for request in capture.by_path(SESSION_CONTEXT_PATH):
            body = request.body.decode("utf-8", errors="replace")
            for needle in (PROMPT, MARKER):
                assert needle not in body, f"{needle!r} leaked to {request.path}: {body}"

        from ingest.models import Session

        session = Session.objects.get(tenant=tenant, tool="goose")
        interval = session.intervals.filter(branch="feature/tokenomics-e2e").first()
        assert interval is not None, f"no interval recorded for feature/tokenomics-e2e\n{logs}"

        # --- OTLP: real shape captured, real receiver behaviour proven ---
        trace_requests = capture.by_path(TRACES_PATH)
        assert trace_requests, f"goose sent no OTLP trace export\n{logs}"

        export = ExportTraceServiceRequest()
        export.ParseFromString(trace_requests[0].body)
        spans = [span for rs in export.resource_spans for ss in rs.scope_spans for span in ss.spans]
        assert any(span.name == "stream_response_from_provider" for span in spans), (
            f"no stream_response_from_provider span in a real Goose export -- the shape "
            f"documented in onboarding/agents/goose.py has changed\n{logs}"
        )
        usage_span = next(span for span in spans if span.name == "stream_response_from_provider")
        attrs = {kv.key: kv.value for kv in usage_span.attributes}
        assert "gen_ai.usage.input_tokens" in attrs, (
            "gen_ai.usage.input_tokens missing from the real span -- Goose's GenAI "
            f"semconv attributes have changed shape\n{logs}"
        )
        assert attrs["gen_ai.provider.name"].string_value == "openai"

        # --- the span is billed: facts land with tokens and a derived cost ---
        from datetime import UTC, datetime

        from pricing.lookup import cost_micros
        from pricing.models import TokenType

        rows = ch.rows(
            f"SELECT model, input_tokens, output_tokens, cache_read_tokens, "
            f"cost_usd_derived_micros FROM {ch.database}.fact_api_request "
            "WHERE tenant_id = {tenant_id:String} AND tool = 'goose' ORDER BY ts",
            tenant_id=str(tenant.pk),
        )
        assert rows, f"no goose fact landed from the replayed trace export\n{logs}"
        for row in rows:
            assert row["model"] == GOOSE_MODEL_ID, row
            expected, missing = cost_micros(
                "openai",
                GOOSE_MODEL_ID,
                {
                    TokenType.INPUT: row["input_tokens"],
                    TokenType.OUTPUT: row["output_tokens"],
                    TokenType.CACHE_READ: row["cache_read_tokens"],
                },
                datetime.now(UTC).date(),
            )
            assert not missing, (row, missing)
            assert row["cost_usd_derived_micros"] == expected > 0, row
        totals = (
            sum(r["input_tokens"] for r in rows),
            sum(r["output_tokens"] for r in rows),
            sum(r["cache_read_tokens"] for r in rows),
        )
        assert totals == (1200, 48, 450), (rows, logs)
    finally:
        llm.stop()
