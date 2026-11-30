"""Container end-to-end test for Reasonix.

Runs the real, published Reasonix CLI in Docker against a fake OpenAI-
compatible LLM (`fake_llm.py`) and a fake Tokenomics backend (`capture.py`), then
replays whatever the Tokenomics sidecar (`agent/adapters/reasonix-tokenomics`) and the
`cc_context.py` hook actually sent through the real receiver, writer and hook
endpoint.

Reasonix has no OpenTelemetry and no hook payload carrying token usage --
that only exists on the extension-protocol JSON-RPC channel the sidecar
speaks to, so the risk this test is actually pinning is that channel: the
sidecar's `_resolve_model` provider lookup, its usage-field arithmetic
(subtracting cache hits out of prompt tokens), and the join between its
`session.id` and the hook's `session_id`.

One deliberate departure from a bare-minimum fake config: the provider is
named `deepseek`, not `fake`. `tokenomics-reasonix-sidecar.py::_resolve_model`
labels a row's `provider` attribute "deepseek" only when the provider's
*name* or *base_url* contains that substring, and falls back to the bare
provider name otherwise. Our price book (`seeded_prices`) is keyed on
`deepseek`, matching every other agent in this repo (`PROVIDER_BY_TOOL`,
`normalise_provider`); a provider literally named "fake" would resolve as an
unpriced model and every cost assertion below would read zero for a reason
that has nothing to do with Reasonix's usage parsing.

Needs Docker. See `conftest.py`'s module docstring for how `agent_container`
is kept out of a default `make test` run.
"""

from __future__ import annotations

import json

import pytest

from pricing.lookup import cost_micros
from tests import test_analytics_clickhouse as _ch_harness
from tests.agent_e2e.capture import LOGS_PATH, SESSION_CONTEXT_PATH
from tests.agent_e2e.conftest import replay, run_agent
from tests.agent_e2e.fake_llm import MARKER, MODEL, PROMPT, USAGE_TURN1, USAGE_TURN2, FakeLLM

ch_conn = _ch_harness.ch_conn
ch_server = _ch_harness.ch_server
ch = _ch_harness.ch

# See test_dsh_container.py's identical comment: `/v1/logs` resolves the
# ingest key on a thread-pool thread (sync_to_async(..., thread_sensitive=
# False)), which does not see a rollback-wrapped transaction's uncommitted
# rows. transaction=True commits them for real instead.
pytestmark = [
    pytest.mark.clickhouse,
    pytest.mark.agent_container,
    pytest.mark.django_db(transaction=True),
]

PROVIDER_NAME = "deepseek"
TOOL_NAME = "write_file"
TOOL_ARGUMENTS = {"path": "notes.txt", "content": "AGENT\n"}

EXPECTED_INPUT_TOKENS = [
    USAGE_TURN1["prompt_tokens"] - USAGE_TURN1["prompt_cache_hit_tokens"],
    USAGE_TURN2["prompt_tokens"] - USAGE_TURN2["prompt_cache_hit_tokens"],
]
EXPECTED_CACHE_READ_TOKENS = [
    USAGE_TURN1["prompt_cache_hit_tokens"],
    USAGE_TURN2["prompt_cache_hit_tokens"],
]
EXPECTED_OUTPUT_TOKENS = [USAGE_TURN1["completion_tokens"], USAGE_TURN2["completion_tokens"]]


def _config_toml(llm_port: int, host_alias: str) -> str:
    return f"""config_version = 1
default_model = "{PROVIDER_NAME}"

[[providers]]
name        = "{PROVIDER_NAME}"
kind        = "openai"
base_url    = "http://{host_alias}:{llm_port}"
models      = ["{MODEL}"]
default     = "{MODEL}"
api_key_env = "FAKE_KEY"
"""


def test_reasonix_end_to_end(
    reasonix_image, workspace, ingest_key, seeded_prices, agent_dir, host_alias, capture, ch
):
    tenant, raw_key = ingest_key
    llm = FakeLLM(TOOL_NAME, TOOL_ARGUMENTS)
    try:
        rx_home = workspace.parent / "rxhome"
        rx_home.mkdir()
        (rx_home / "config.toml").write_text(_config_toml(llm.port, host_alias))
        # Provider requests resolve the API key from `<Reasonix home>/.env`
        # only -- CONFIG_PATHS.md is explicit that an inherited shell
        # environment variable is *not* a runtime fallback for it, unlike
        # everywhere else in this repo's own tooling. Setting FAKE_KEY as a
        # container env var (as dsh's DEEPSEEK_API_KEY works) 404s with
        # "missing env FAKE_KEY".
        (rx_home / ".env").write_text("FAKE_KEY=x\n")

        env = {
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
            (str(rx_home), "/home/agent/.reasonix", "rw"),
        ]
        # Plugin install is copy-mode (no --link): it works straight from the
        # read-only /opt/tokenomics mount, where a link target would not (Reasonix
        # refuses a link source outside /work and /home/agent).
        command = (
            "reasonix plugin install /opt/tokenomics/adapters/reasonix-tokenomics --yes && "
            f'cd /work && reasonix run --auto --model {PROVIDER_NAME} -p "{PROMPT}"; '
            "sleep 3; python3 /opt/tokenomics/hooks/cc_context.py --flush; sleep 1"
        )
        logs = run_agent(reasonix_image, command, env, mounts, timeout=180)

        assert len(llm.requests) == 2, logs
        assert (workspace / "notes.txt").read_text().strip() == MARKER, logs

        collected = replay(capture, tenant, raw_key, ch)
        # The sidecar's JSON-RPC-derived OTLP stream must never carry prompt
        # text, tool output, or even the edited path -- see
        # tokenomics-reasonix-sidecar.py's module docstring: it reads only `usage`
        # off `provider.response` and forwards nothing else.
        for record in collected:
            blob = json.dumps(record)
            for needle in (PROMPT, MARKER, "notes.txt"):
                assert needle not in blob, f"{needle!r} leaked into an event row: {blob}"
        for request in capture.by_path(LOGS_PATH):
            body = request.body.decode("utf-8", errors="replace")
            for needle in (PROMPT, MARKER, "notes.txt"):
                assert needle not in body, f"{needle!r} leaked to {request.path}: {body}"
        # The hook stream (same cc_context.py every agent in this repo drives)
        # is a different invariant: naming *which* file the agent touched is
        # line attribution's whole point, opted into here via
        # TOKENOMICS_LINE_ATTRIBUTION, but the prompt and the file's content must
        # still never appear.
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
        assert [row["tool"] for row in rows] == ["reasonix", "reasonix"]
        assert [row["model"] for row in rows] == [MODEL, MODEL]
        assert [row["input_tokens"] for row in rows] == EXPECTED_INPUT_TOKENS
        assert [row["cache_read_tokens"] for row in rows] == EXPECTED_CACHE_READ_TOKENS
        assert [row["output_tokens"] for row in rows] == EXPECTED_OUTPUT_TOKENS

        session_ids = {row["session_id"] for row in rows}
        assert len(session_ids) == 1
        session_id = session_ids.pop()
        assert session_id

        for row, tokens in zip(
            rows,
            [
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
            ],
            strict=True,
        ):
            expected_micros, missing = cost_micros(
                PROVIDER_NAME, MODEL, tokens, tenant.created_at.date()
            )
            assert not missing
            assert row["cost_usd_derived_micros"] == expected_micros
            assert row["cost_usd_derived_micros"] > 0

        # The sidecar's own tool.before/tool.after pairing (no call id exists
        # on Reasonix's wire; tokenomics-reasonix-sidecar.py mints one and measures
        # the call sidecar-side) -- see agg_session_tool_call, which keys on
        # exactly this (tenant, session, tool, call_id) pair.
        tool_call_rows = ch.rows(
            f"SELECT attributes FROM {ch.database}.event_raw "
            "WHERE tenant_id = {tenant_id:String} AND event_name = 'reasonix.tool_call'",
            tenant_id=str(tenant.pk),
        )
        tool_result_rows = ch.rows(
            f"SELECT attributes FROM {ch.database}.event_raw "
            "WHERE tenant_id = {tenant_id:String} AND event_name = 'reasonix.tool_result'",
            tenant_id=str(tenant.pk),
        )
        assert tool_call_rows, f"no reasonix.tool_call row landed\n{logs}"
        assert tool_result_rows, f"no reasonix.tool_result row landed\n{logs}"
        assert any(row["attributes"].get("tool_name") == TOOL_NAME for row in tool_call_rows)

        call_ids = {row["attributes"].get("call_id") for row in tool_call_rows}
        result_call_ids = {row["attributes"].get("call_id") for row in tool_result_rows}
        assert "" not in call_ids, f"reasonix.tool_call call_id was empty\n{logs}"
        assert "" not in result_call_ids, f"reasonix.tool_result call_id was empty\n{logs}"
        assert call_ids & result_call_ids, (
            f"reasonix.tool_call and reasonix.tool_result call_id do not match: "
            f"{call_ids} vs {result_call_ids}\n{logs}"
        )
        durations = [int(row["attributes"].get("duration_ms", 0)) for row in tool_result_rows]
        assert durations and all(d > 0 for d in durations), (
            f"reasonix.tool_result duration_ms was not positive: {durations}\n{logs}"
        )

        from ingest.models import Session

        session = Session.objects.get(tenant=tenant, tool="reasonix")
        assert session.session_id == session_id, (
            "the hook's session id must equal the OTLP usage stream's session id "
            "-- this is the join the whole per-PR attribution claim rests on"
        )
        interval = session.intervals.filter(branch="feature/tokenomics-e2e").first()
        assert interval is not None, f"no interval recorded feature/tokenomics-e2e\n{logs}"
    finally:
        llm.stop()
