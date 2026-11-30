"""Container end-to-end test for dsh (DeepSeek Harness).

Runs the real, published dsh CLI in Docker against a fake OpenAI-compatible
LLM (`fake_llm.py`) and a fake Tokenomics backend (`capture.py`), then replays
whatever dsh's session-telemetry exporter and the `cc_context.py` hook
actually sent through the real receiver (`otlp.views`), writer
(`otlp.management.commands.otlp_writer`) and hook endpoint (`ingest.views`).

Two things are genuinely at risk and worth a real container for: dsh's SSE
parser (`translate.ts`) accepting our usage chunk shapes, and the join
between the OTLP usage stream (keyed by `session.id`) and the hook's
session-context stream (keyed by the same id) that the whole per-PR
attribution claim rests on.

Needs Docker. See `conftest.py`'s module docstring for how `agent_container`
is kept out of a default `make test` run.
"""

from __future__ import annotations

import json

import pytest

from onboarding.agents.base import SetupContext
from onboarding.agents.dsh import cordis_patch
from pricing.lookup import cost_micros
from tests import test_analytics_clickhouse as _ch_harness
from tests.agent_e2e.capture import LOGS_PATH, SESSION_CONTEXT_PATH
from tests.agent_e2e.conftest import replay, run_agent
from tests.agent_e2e.fake_llm import MARKER, MODEL, PROMPT, USAGE_TURN1, USAGE_TURN2, FakeLLM

# Reuse the throwaway-database-with-shipped-migrations harness rather than
# reimplementing it: assigning the fixture functions onto this module's
# namespace is enough for pytest to find them here too.
ch_conn = _ch_harness.ch_conn
ch_server = _ch_harness.ch_server
ch = _ch_harness.ch

# transaction=True, not the default rollback-wrapped django_db: `/v1/logs` is a
# real async view, and `common.ingest_keys.aresolve` resolves the key with
# `sync_to_async(..., thread_sensitive=False)` -- a different thread, and
# therefore a different DB connection, than the one holding this test's
# fixtures. A wrapped transaction is invisible across that boundary; the
# tenant and ingest key this test creates would 401 forever. Committing them
# for real is what makes the assertion actually exercise authentication
# instead of coincidentally matching what a lookup failure also returns.
pytestmark = [
    pytest.mark.clickhouse,
    pytest.mark.agent_container,
    pytest.mark.django_db(transaction=True),
]

TOOL_NAME = "bash"
TOOL_ARGUMENTS = {"command": "printf AGENT >> notes.txt", "description": "append a marker"}

# dsh's `mapUsage` subtracts cache hits out of prompt_tokens before reporting
# inputTokens (translate.ts); expected fact-table figures, one row per turn.
EXPECTED_INPUT_TOKENS = [
    USAGE_TURN1["prompt_tokens"] - USAGE_TURN1["prompt_cache_hit_tokens"],
    USAGE_TURN2["prompt_tokens"] - USAGE_TURN2["prompt_cache_hit_tokens"],
]
EXPECTED_CACHE_READ_TOKENS = [
    USAGE_TURN1["prompt_cache_hit_tokens"],
    USAGE_TURN2["prompt_cache_hit_tokens"],
]
EXPECTED_OUTPUT_TOKENS = [USAGE_TURN1["completion_tokens"], USAGE_TURN2["completion_tokens"]]


def test_dsh_end_to_end(
    dsh_image, workspace, ingest_key, seeded_prices, agent_dir, host_alias, capture, ch
):
    tenant, raw_key = ingest_key
    llm = FakeLLM(TOOL_NAME, TOOL_ARGUMENTS)
    try:
        dsh_home = workspace.parent / "dshhome"
        dsh_home.mkdir()
        patch = cordis_patch(
            SetupContext(
                tenant_slug=tenant.slug,
                tenant_name=tenant.name,
                endpoint=f"http://{host_alias}:{capture.port}",
                ingest_key=raw_key,
            ),
            plugin_path="/opt/tokenomics/adapters/dsh-tokenomics.mjs",
            logs_url=f"http://{host_alias}:{capture.port}{LOGS_PATH}",
            scheduled_delay_ms=200,
        )
        (dsh_home / "cordis.patch.yml").write_text(patch)

        env = {
            "DEEPSEEK_API_KEY": "fake",
            "DEEPSEEK_BASE_URL": f"http://{host_alias}:{llm.port}",
            "TOKENOMICS_ENDPOINT": f"http://{host_alias}:{capture.port}",
            "TOKENOMICS_TOKEN": raw_key,
            "TOKENOMICS_HOOK_PATH": "/opt/tokenomics/hooks/cc_context.py",
            "TOKENOMICS_STATE_DIR": "/tmp/tokenomics-state",
            "TOKENOMICS_LINE_ATTRIBUTION": "1",
            "GIT_AUTHOR_NAME": "Tokenomics E2E",
            "GIT_AUTHOR_EMAIL": "tokenomics-e2e@example.test",
            "GIT_COMMITTER_NAME": "Tokenomics E2E",
            "GIT_COMMITTER_EMAIL": "tokenomics-e2e@example.test",
        }
        mounts = [
            (str(agent_dir), "/opt/tokenomics", "ro"),
            (str(workspace), "/work", "rw"),
            (str(dsh_home), "/home/agent/.dsh", "rw"),
        ]
        command = (
            f'cd /work && dsh --profile headless "{PROMPT}"; '
            "sleep 3; python3 /opt/tokenomics/hooks/cc_context.py --flush; sleep 1"
        )
        logs = run_agent(dsh_image, command, env, mounts, timeout=180)

        assert len(llm.requests) == 2, logs
        assert (workspace / "notes.txt").read_text().strip() == MARKER, logs

        collected = replay(capture, tenant, raw_key, ch)
        # The OTLP usage stream must never carry prompt text, tool output, or
        # even the edited path -- that is dsh's own redaction plugin's whole
        # job (see agent/adapters/dsh-tokenomics.mjs), reducing every record to
        # token counts and tool names before it ever reaches /v1/logs.
        for record in collected:
            blob = json.dumps(record)
            for needle in (PROMPT, MARKER, "notes.txt"):
                assert needle not in blob, f"{needle!r} leaked into an event row: {blob}"
        for request in capture.by_path(LOGS_PATH):
            body = request.body.decode("utf-8", errors="replace")
            for needle in (PROMPT, MARKER, "notes.txt"):
                assert needle not in body, f"{needle!r} leaked to {request.path}: {body}"
        # The hook stream is a different invariant: it is allowed to name
        # *which* file the agent touched (that is line attribution's whole
        # point, opted into here via TOKENOMICS_LINE_ATTRIBUTION), but never the
        # prompt or the file's content.
        for request in capture.by_path(SESSION_CONTEXT_PATH):
            body = request.body.decode("utf-8", errors="replace")
            for needle in (PROMPT, MARKER):
                assert needle not in body, f"{needle!r} leaked to {request.path}: {body}"

        rows = ch.rows(
            "SELECT tool, model, input_tokens, output_tokens, cache_read_tokens, "
            "cost_usd_derived_micros, session_id "
            f"FROM {ch.database}.fact_api_request "
            "WHERE tenant_id = {tenant_id:String} ORDER BY ts",
            tenant_id=str(tenant.pk),
        )
        assert len(rows) == 2, f"expected 2 fact rows, got {rows}\n{logs}"
        assert [row["tool"] for row in rows] == ["dsh", "dsh"]
        assert [row["model"] for row in rows] == [MODEL, MODEL]
        assert [row["input_tokens"] for row in rows] == EXPECTED_INPUT_TOKENS
        assert [row["cache_read_tokens"] for row in rows] == EXPECTED_CACHE_READ_TOKENS
        assert [row["output_tokens"] for row in rows] == EXPECTED_OUTPUT_TOKENS

        session_ids = {row["session_id"] for row in rows}
        assert len(session_ids) == 1
        session_id = session_ids.pop()
        assert session_id

        per_row_tokens = [
            {
                "input": EXPECTED_INPUT_TOKENS[0],
                "output": EXPECTED_OUTPUT_TOKENS[0],
                "cache_read": EXPECTED_CACHE_READ_TOKENS[0],
            },
            {
                "input": EXPECTED_INPUT_TOKENS[1],
                "output": EXPECTED_OUTPUT_TOKENS[1],
                "cache_read": EXPECTED_CACHE_READ_TOKENS[1],
            },
        ]
        on_date = tenant.created_at.date()
        for row, tokens in zip(rows, per_row_tokens, strict=True):
            expected_micros, missing = cost_micros("deepseek", MODEL, tokens, on_date)
            assert not missing
            assert row["cost_usd_derived_micros"] == expected_micros
            assert row["cost_usd_derived_micros"] > 0

        tool_call_rows = ch.rows(
            f"SELECT attributes FROM {ch.database}.event_raw "
            "WHERE tenant_id = {tenant_id:String} AND event_name = 'dsh.tool_call'",
            tenant_id=str(tenant.pk),
        )
        assert tool_call_rows, f"no dsh.tool_call row landed\n{logs}"
        assert any(row["attributes"].get("tool_name") == "bash" for row in tool_call_rows)

        # Per-session panel timing skeleton: dsh's own turn/step boundaries
        # and routed model metadata must reach event_raw, not just the usage
        # rows -- these are what agg_session_step
        # (0022_session_step_aggregates.sql) is keyed on.
        step_start_rows = ch.rows(
            f"SELECT attributes FROM {ch.database}.event_raw "
            "WHERE tenant_id = {tenant_id:String} AND event_name = 'dsh.step_start'",
            tenant_id=str(tenant.pk),
        )
        assert step_start_rows, f"no dsh.step_start row landed\n{logs}"

        request_context_rows = ch.rows(
            f"SELECT attributes FROM {ch.database}.event_raw "
            "WHERE tenant_id = {tenant_id:String} AND event_name = 'dsh.request_context'",
            tenant_id=str(tenant.pk),
        )
        assert request_context_rows, f"no dsh.request_context row landed\n{logs}"
        # `context_window` must always be present as a key even when the fake
        # route advertises no window -- "" is a real state (see dsh.py's
        # `_request_context`), not a missing attribute.
        assert all("context_window" in row["attributes"] for row in request_context_rows)

        # tool_call/tool_result must carry the same call_id -- this is the
        # pairing agg_session_tool_call keys its (tenant, session, tool,
        # call_id) rows on.
        tool_result_rows = ch.rows(
            f"SELECT attributes FROM {ch.database}.event_raw "
            "WHERE tenant_id = {tenant_id:String} AND event_name = 'dsh.tool_result'",
            tenant_id=str(tenant.pk),
        )
        assert tool_result_rows, f"no dsh.tool_result row landed\n{logs}"
        call_ids = {row["attributes"].get("call_id") for row in tool_call_rows}
        result_call_ids = {row["attributes"].get("call_id") for row in tool_result_rows}
        assert call_ids, f"dsh.tool_call rows carried no call_id\n{logs}"
        assert "" not in call_ids, f"dsh.tool_call call_id was empty\n{logs}"
        assert "" not in result_call_ids, f"dsh.tool_result call_id was empty\n{logs}"
        assert call_ids & result_call_ids, (
            f"dsh.tool_call and dsh.tool_result call_id do not match: "
            f"{call_ids} vs {result_call_ids}\n{logs}"
        )

        from ingest.models import Session

        session = Session.objects.get(tenant=tenant, tool="dsh")
        assert session.session_id == session_id, (
            "the hook's session id must equal the OTLP usage stream's session id "
            "-- this is the join the whole per-PR attribution claim rests on"
        )
        interval = session.intervals.filter(branch="feature/tokenomics-e2e").first()
        assert interval is not None, f"no interval recorded feature/tokenomics-e2e\n{logs}"
    finally:
        llm.stop()
