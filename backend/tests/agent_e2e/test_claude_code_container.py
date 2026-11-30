"""Container end-to-end test for Claude Code.

Runs the real, published Claude Code CLI in Docker against a fake Anthropic
Messages API (`fake_anthropic.py`) and a fake Tokenomics backend (`capture.py`),
then replays whatever Claude Code's own OTLP exporter and the `cc_context.py`
hook actually sent through the real receiver (`otlp.views`), writer
(`otlp.management.commands.otlp_writer`) and hook endpoint (`ingest.views`).

Confirmed empirically against the pinned release before writing this test
(`ANTHROPIC_BASE_URL` pointed at a raw capture server): Claude Code speaks the
real Anthropic Messages API (`POST /v1/messages?beta=true`, SSE, `x-api-key`),
its managed-settings route is genuinely non-interactive (no approval dialog
fires for an `OTEL_EXPORTER_OTLP_ENDPOINT` delivered via
`/etc/claude-code/managed-settings.json` -- only a developer-set one prompts),
and its own tool schema for `Bash` is `{"command", "description", ...}`. The
managed-settings snippet is rendered through `onboarding.agents.claude_code`
itself so this test and the onboarding descriptor cannot drift apart -- only
a `permissions.allow` block is added on top, since a shipped snippet has no
reason to carry the blanket tool approval a disposable test container needs.

Needs Docker. See `conftest.py`'s module docstring for how `agent_container`
is kept out of a default `make test` run.
"""

from __future__ import annotations

import json

import pytest

from onboarding.agents import claude_code
from onboarding.agents.base import SetupContext
from pricing.lookup import cost_micros
from tests import test_analytics_clickhouse as _ch_harness
from tests.agent_e2e.capture import LOGS_PATH, SESSION_CONTEXT_PATH
from tests.agent_e2e.conftest import replay, run_agent
from tests.agent_e2e.fake_anthropic import (
    MARKER,
    MODEL,
    PROMPT,
    USAGE_TURN1,
    USAGE_TURN2,
    FakeAnthropic,
)

ch_conn = _ch_harness.ch_conn
ch_server = _ch_harness.ch_server
ch = _ch_harness.ch

# See test_dsh_container.py for why `transaction=True`: `/v1/logs` resolves
# the ingest key on a different thread/connection than the one holding this
# test's fixtures.
pytestmark = [
    pytest.mark.clickhouse,
    pytest.mark.agent_container,
    pytest.mark.django_db(transaction=True),
]

TOOL_ARGUMENTS = {"command": "printf AGENT >> notes.txt", "description": "append a marker"}


def _snippet(descriptor, snippet_id: str) -> str:
    return next(item.content for item in descriptor.snippets if item.id == snippet_id)


@pytest.fixture
def seeded_claude_prices(db):
    from datetime import date

    from pricing.lookup import invalidate
    from pricing.models import ModelPrice, TokenType

    rates = {
        TokenType.INPUT: 5_000_000,
        TokenType.OUTPUT: 25_000_000,
        TokenType.CACHE_READ: 500_000,
        TokenType.CACHE_CREATION: 6_250_000,
    }
    for token_type, price in rates.items():
        ModelPrice.objects.create(
            provider="anthropic",
            model=MODEL,
            token_type=token_type,
            usd_micros_per_million_tokens=price,
            valid_from=date(2025, 1, 1),
            source="test",
        )
    invalidate()
    return rates


def test_claude_code_end_to_end(
    claude_code_image,
    workspace,
    ingest_key,
    seeded_claude_prices,
    agent_dir,
    host_alias,
    capture,
    ch,
):
    tenant, raw_key = ingest_key
    llm = FakeAnthropic(TOOL_ARGUMENTS)
    try:
        context = SetupContext(
            tenant_slug=tenant.slug,
            tenant_name=tenant.name,
            endpoint=f"http://{host_alias}:{capture.port}",
            ingest_key=raw_key,
            collect_local_repos=True,
            collect_unknown_repos=True,
        )
        descriptor = claude_code.build(context)
        managed = json.loads(_snippet(descriptor, "managed-settings"))
        # The only addition a shipped policy has no reason to carry: this
        # container has nothing else running in it, so blanket tool approval
        # costs nothing and a permission prompt would otherwise hang `-p`
        # forever with no user to answer it.
        managed["permissions"] = {"allow": ["Bash", "Write", "Edit", "NotebookEdit"]}

        managed_dir = workspace.parent / "managed-settings"
        managed_dir.mkdir()
        (managed_dir / "managed-settings.json").write_text(json.dumps(managed))

        env = {
            "ANTHROPIC_BASE_URL": f"http://{host_alias}:{llm.port}",
            "ANTHROPIC_API_KEY": "tokenomics-e2e-fake-key",
            "DISABLE_AUTOUPDATER": "1",
            "DISABLE_ERROR_REPORTING": "1",
            "GIT_AUTHOR_NAME": "Tokenomics E2E",
            "GIT_AUTHOR_EMAIL": "tokenomics-e2e@example.test",
            "GIT_COMMITTER_NAME": "Tokenomics E2E",
            "GIT_COMMITTER_EMAIL": "tokenomics-e2e@example.test",
        }
        mounts = [
            # Only the hooks directory, matching managed-settings.json's own
            # hardcoded `/opt/tokenomics/cc_context.py` -- unlike dsh/Reasonix,
            # Claude Code has no adapter, so nothing else under agent/ is
            # needed inside the container.
            (str(agent_dir / "hooks"), "/opt/tokenomics", "ro"),
            (str(managed_dir), "/etc/claude-code", "ro"),
            (str(workspace), "/work", "rw"),
        ]
        command = f'cd /work && claude -p "{PROMPT}"; sleep 2'
        logs = run_agent(claude_code_image, command, env, mounts, timeout=180)

        assert len(llm.requests) == 2, logs
        assert (workspace / "notes.txt").read_text().strip() == MARKER, logs

        collected = replay(capture, tenant, raw_key, ch)
        for record in collected:
            blob = json.dumps(record)
            for needle in (PROMPT, MARKER, "notes.txt"):
                assert needle not in blob, f"{needle!r} leaked into an event row: {blob}"
        for request in capture.by_path(LOGS_PATH):
            body = request.body
            for needle in (PROMPT.encode(), MARKER.encode(), b"notes.txt"):
                assert needle not in body, f"{needle!r} leaked to {request.path}"
        for request in capture.by_path(SESSION_CONTEXT_PATH):
            body = request.body.decode("utf-8", errors="replace")
            for needle in (PROMPT, MARKER, "notes.txt"):
                assert needle not in body, f"{needle!r} leaked to {request.path}: {body}"

        rows = ch.rows(
            "SELECT tool, model, input_tokens, output_tokens, cache_read_tokens, "
            "cache_creation_tokens, cost_usd_derived_micros, session_id "
            f"FROM {ch.database}.fact_api_request "
            "WHERE tenant_id = {tenant_id:String} ORDER BY ts",
            tenant_id=str(tenant.pk),
        )
        assert len(rows) == 2, f"expected 2 fact rows, got {rows}\n{logs}"
        assert [row["tool"] for row in rows] == ["claude_code", "claude_code"]
        assert [row["model"] for row in rows] == [MODEL, MODEL]
        assert [row["input_tokens"] for row in rows] == [
            USAGE_TURN1["input_tokens"],
            USAGE_TURN2["input_tokens"],
        ]
        assert [row["output_tokens"] for row in rows] == [
            USAGE_TURN1["output_tokens"],
            USAGE_TURN2["output_tokens"],
        ]
        assert [row["cache_read_tokens"] for row in rows] == [
            USAGE_TURN1["cache_read_input_tokens"],
            USAGE_TURN2["cache_read_input_tokens"],
        ]
        assert [row["cache_creation_tokens"] for row in rows] == [
            USAGE_TURN1["cache_creation_input_tokens"],
            USAGE_TURN2["cache_creation_input_tokens"],
        ]

        session_ids = {row["session_id"] for row in rows}
        assert len(session_ids) == 1
        session_id = session_ids.pop()
        assert session_id

        on_date = tenant.created_at.date()
        for row, usage in zip(rows, (USAGE_TURN1, USAGE_TURN2), strict=True):
            tokens = {
                "input": usage["input_tokens"],
                "output": usage["output_tokens"],
                "cache_read": usage["cache_read_input_tokens"],
                "cache_creation": usage["cache_creation_input_tokens"],
            }
            expected_micros, missing = cost_micros("anthropic", MODEL, tokens, on_date)
            assert not missing
            assert row["cost_usd_derived_micros"] == expected_micros
            assert row["cost_usd_derived_micros"] > 0

        from ingest.models import Session

        session = Session.objects.get(tenant=tenant, tool="claude_code")
        assert session.session_id == session_id, (
            "the hook's session id must equal the OTLP usage stream's session id "
            "-- this is the join the whole per-PR attribution claim rests on"
        )
        interval = session.intervals.filter(branch="feature/tokenomics-e2e").first()
        assert interval is not None, f"no interval recorded feature/tokenomics-e2e\n{logs}"
    finally:
        llm.stop()
