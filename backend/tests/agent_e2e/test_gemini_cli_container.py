"""Container end-to-end test for Gemini CLI.

Runs the real, published Gemini CLI in Docker against a fake Gemini
generateContent API (`fake_gemini.py`) and a fake Tokenomics backend (`capture.py`),
then replays whatever Gemini CLI's OTLP exporter and the `cc_context.py` hook
actually sent through the real receiver, writer and hook endpoint.

Confirmed empirically against the pinned release, not assumed from docs (see
`backend/tests/containers/gemini_cli/Dockerfile`):

- The model API honours `GOOGLE_GEMINI_BASE_URL` (found by grepping the
  installed `@google/genai` client, then confirmed against real traffic).
- `telemetry.otlpEndpoint` in settings.json takes the **bare** endpoint on
  this pin -- the exporter appends `/v1/logs`/`/v1/metrics`/`/v1/traces`
  itself. An older release instead posted every signal to the bare endpoint
  with no suffix at all (a known upstream bug); either way, the exact
  behaviour is a property of the pinned version, which is why this is a
  container test and not just a decoder unit test.
- OTLP headers are not a settings.json concept -- `OTEL_EXPORTER_OTLP_HEADERS`
  is read directly by the underlying OpenTelemetry exporter.
- Non-interactive API-key auth needs `security.auth.selectedType` set
  explicitly, and `security.folderTrust.enabled: false` avoids a second,
  unrelated interactive prompt on a container's first look at `/work`.
- `--model` is passed explicitly to bypass Gemini CLI's own routing
  classifier (a side call that picks "flash" vs "pro" per turn) -- without
  it, which model lands in `fact_api_request.model` depends on a classifier
  response schema that has already changed once between releases (see
  `fake_gemini.py`'s `_classifier_response`), and pinning the model pins the
  bill.

`onboarding.agents.gemini_cli.gemini_settings_json()` is reused verbatim for
the whole settings.json (auth, telemetry and hooks together -- there is no
separate hooks file for this agent), so this test and the onboarding
descriptor cannot drift apart.

Needs Docker. See `conftest.py`'s module docstring for how `agent_container`
is kept out of a default `make test` run.
"""

from __future__ import annotations

import json

import pytest

from onboarding.agents.base import SetupContext
from onboarding.agents.gemini_cli import gemini_settings_json
from pricing.lookup import cost_micros
from tests import test_analytics_clickhouse as _ch_harness
from tests.agent_e2e.capture import LOGS_PATH, SESSION_CONTEXT_PATH
from tests.agent_e2e.conftest import replay, run_agent
from tests.agent_e2e.fake_gemini import MARKER, PROMPT, USAGE_TURN1, USAGE_TURN2, FakeGemini

ch_conn = _ch_harness.ch_conn
ch_server = _ch_harness.ch_server
ch = _ch_harness.ch

pytestmark = [
    pytest.mark.clickhouse,
    pytest.mark.agent_container,
    pytest.mark.django_db(transaction=True),
]


def _shell_quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


TOOL_ARGUMENTS = {"command": "printf AGENT >> notes.txt", "description": "append a marker"}
# Passed to `gemini -m` so the request always lands on a fixed model instead
# of whatever Gemini CLI's own routing classifier would have chosen.
PINNED_MODEL = "gemini-3.5-flash"


@pytest.fixture
def seeded_gemini_prices(db):
    from datetime import date

    from pricing.lookup import invalidate
    from pricing.models import ModelPrice, TokenType

    rates = {
        TokenType.INPUT: 300_000,
        TokenType.OUTPUT: 2_500_000,
        TokenType.CACHE_READ: 75_000,
        TokenType.REASONING: 2_500_000,
    }
    for token_type, price in rates.items():
        ModelPrice.objects.create(
            provider="google",
            model=PINNED_MODEL,
            token_type=token_type,
            usd_micros_per_million_tokens=price,
            valid_from=date(2025, 1, 1),
            source="test",
        )
    invalidate()
    return rates


def test_gemini_cli_end_to_end(
    gemini_cli_image,
    workspace,
    ingest_key,
    seeded_gemini_prices,
    agent_dir,
    host_alias,
    capture,
    ch,
):
    tenant, raw_key = ingest_key
    llm = FakeGemini(TOOL_ARGUMENTS)
    try:
        context = SetupContext(
            tenant_slug=tenant.slug,
            tenant_name=tenant.name,
            endpoint=f"http://{host_alias}:{capture.port}",
            ingest_key=raw_key,
            collect_local_repos=True,
            collect_unknown_repos=True,
        )
        settings = gemini_settings_json(context)

        gemini_home = workspace.parent / "geminihome"
        gemini_home.mkdir()
        (gemini_home / "settings.json").write_text(json.dumps(settings))

        env = {
            "GOOGLE_GEMINI_BASE_URL": f"http://{host_alias}:{llm.port}",
            "GEMINI_API_KEY": "tokenomics-e2e-fake-key",
            # settings.json has no header field for the OTLP exporter -- see
            # onboarding/agents/gemini_cli.py's notes.
            "OTEL_EXPORTER_OTLP_HEADERS": f"Authorization=Bearer {raw_key}",
            "TOKENOMICS_ENDPOINT": f"http://{host_alias}:{capture.port}",
            "TOKENOMICS_TOKEN": raw_key,
            "GIT_AUTHOR_NAME": "Tokenomics E2E",
            "GIT_AUTHOR_EMAIL": "tokenomics-e2e@example.test",
            "GIT_COMMITTER_NAME": "Tokenomics E2E",
            "GIT_COMMITTER_EMAIL": "tokenomics-e2e@example.test",
        }
        mounts = [
            (str(agent_dir), "/opt/tokenomics", "ro"),
            (str(gemini_home), "/home/agent/.gemini", "rw"),
            (str(workspace), "/work", "rw"),
        ]
        # The prompt is piped via stdin, not passed as a positional argument:
        # the OTel Node SDK's default process resource detector puts the
        # whole argv in a `process.command_args` *resource* attribute on
        # every export, and a prompt on the command line would sit right in
        # it (found by running the real binary this way first). Server-side,
        # `ALLOWED_RESOURCE_ATTRIBUTES` already excludes it, but a real
        # developer's shell history and `ps aux` would still show it -- worth
        # avoiding at the source rather than relying on the receiver alone.
        command = (
            f"cd /work && printf '%s' {_shell_quote(PROMPT)} | "
            f"gemini --approval-mode yolo --model {PINNED_MODEL}; "
            "sleep 2; python3 /opt/tokenomics/hooks/cc_context.py --flush; sleep 1"
        )
        logs = run_agent(gemini_cli_image, command, env, mounts, timeout=180)

        assert len(llm.requests) == 2, logs
        assert llm.model_used == PINNED_MODEL, (llm.model_used, logs)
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
            "cost_usd_derived_micros, session_id "
            f"FROM {ch.database}.fact_api_request "
            "WHERE tenant_id = {tenant_id:String} ORDER BY ts",
            tenant_id=str(tenant.pk),
        )
        assert len(rows) == 2, f"expected 2 fact rows, got {rows}\n{logs}"
        assert [row["tool"] for row in rows] == ["gemini_cli", "gemini_cli"]
        assert [row["model"] for row in rows] == [PINNED_MODEL, PINNED_MODEL]
        assert [row["input_tokens"] for row in rows] == [
            USAGE_TURN1["promptTokenCount"],
            USAGE_TURN2["promptTokenCount"],
        ]
        assert [row["output_tokens"] for row in rows] == [
            USAGE_TURN1["candidatesTokenCount"],
            USAGE_TURN2["candidatesTokenCount"],
        ]
        assert [row["cache_read_tokens"] for row in rows] == [
            USAGE_TURN1["cachedContentTokenCount"],
            USAGE_TURN2["cachedContentTokenCount"],
        ]

        session_ids = {row["session_id"] for row in rows}
        assert len(session_ids) == 1
        session_id = session_ids.pop()
        assert session_id

        on_date = tenant.created_at.date()
        for row, usage in zip(rows, (USAGE_TURN1, USAGE_TURN2), strict=True):
            tokens = {
                "input": usage["promptTokenCount"],
                "output": usage["candidatesTokenCount"],
                "cache_read": usage["cachedContentTokenCount"],
            }
            expected_micros, missing = cost_micros("google", PINNED_MODEL, tokens, on_date)
            assert not missing
            assert row["cost_usd_derived_micros"] == expected_micros
            assert row["cost_usd_derived_micros"] > 0

        from ingest.models import Session

        session = Session.objects.get(tenant=tenant, tool="gemini_cli")
        assert session.session_id == session_id, (
            "the hook's session id must equal the OTLP usage stream's session id "
            "-- this is the join the whole per-PR attribution claim rests on"
        )
        interval = session.intervals.filter(branch="feature/tokenomics-e2e").first()
        assert interval is not None, f"no interval recorded feature/tokenomics-e2e\n{logs}"
    finally:
        llm.stop()
