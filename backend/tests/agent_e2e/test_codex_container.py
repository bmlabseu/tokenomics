"""Container end-to-end test for OpenAI Codex CLI.

Runs the real, published Codex CLI in Docker against a fake OpenAI Responses
API (`fake_responses.py`) and a fake Tokenomics backend (`capture.py`), then replays
whatever Codex's OTLP exporter and the `cc_context.py` hook actually sent
through the real receiver, writer and hook endpoint.

Two things were confirmed empirically against the pinned release, not
assumed from docs, and both drifted from an earlier Codex release tested
along the way -- see `backend/tests/containers/codex/Dockerfile`:

- Codex speaks the OpenAI **Responses** API (`POST /responses`), not Chat
  Completions -- `onboarding/agents/codex.py`'s `[otel]` snippet already
  assumed this for token accounting, but the request path is unlisted there.
- The built-in `openai` model provider on this pin no longer honours
  `OPENAI_BASE_URL` -- it dials a hardcoded WebSocket endpoint at
  `api.openai.com` regardless. A custom `[model_providers.fake]` entry in
  `config.toml` (`base_url`, `wire_api = "responses"`) is the only way left
  to point Codex at a fake endpoint, and the shell tool was renamed from
  `shell` to `exec_command` between the two releases tested.
- `codex exec`'s sandbox defaults to a bubblewrap-based read-only jail that a
  container without `CAP_SYS_ADMIN`/user namespaces cannot satisfy;
  `-s danger-full-access` is the honest choice for a throwaway, already-
  isolated test container -- not a real deployment recommendation.

`onboarding.agents.codex.build()`'s own `[otel]` snippet is reused verbatim
for the telemetry half of `config.toml`, with only the fake `model_providers`
entry appended, so this test and the onboarding descriptor cannot drift apart
on the part that ships to customers.

BLOCKED, documented rather than worked around: the git-context hook's own
half (session/branch join) does not verify on this pin. Hooks require
`--dangerously-bypass-hook-trust` to run at all in a non-interactive
container (present below); once that is set, `SessionStart` genuinely
executes (`hook: SessionStart Completed` in the CLI's own output) but every
file write the hook makes -- to the bind-mounted workdir, to `$HOME`, even to
`/tmp` -- is invisible both from the host and from a `docker exec` into the
*same, still-running* container. Codex runs hooks inside a sandbox whose
filesystem is not the one tool calls or the shell see, and nothing in
`codex exec --help` (`-s`, `--dangerously-bypass-hook-trust`,
`--dangerously-bypass-approvals-and-sandbox`) grants hooks a writable view of
it. `cc_context.py` cannot spool what it cannot write, so no session-context
upload happens and there is nothing to assert on session/branch attribution
for Codex today -- see `test_codex_hook_session_join_is_blocked` below,
which documents this precisely rather than silently omitting the check.
Re-verify against a newer Codex release before assuming this is permanent.

Needs Docker. See `conftest.py`'s module docstring for how `agent_container`
is kept out of a default `make test` run.
"""

from __future__ import annotations

import json

import pytest

from onboarding.agents import codex
from onboarding.agents.base import SetupContext
from pricing.lookup import cost_micros
from tests import test_analytics_clickhouse as _ch_harness
from tests.agent_e2e.capture import LOGS_PATH, SESSION_CONTEXT_PATH
from tests.agent_e2e.conftest import replay, run_agent
from tests.agent_e2e.fake_responses import (
    MARKER,
    MODEL,
    PROMPT,
    USAGE_TURN1,
    USAGE_TURN2,
    FakeResponses,
)

ch_conn = _ch_harness.ch_conn
ch_server = _ch_harness.ch_server
ch = _ch_harness.ch

pytestmark = [
    pytest.mark.clickhouse,
    pytest.mark.agent_container,
    pytest.mark.django_db(transaction=True),
]

TOOL_ARGUMENTS = {"cmd": "printf AGENT >> notes.txt", "workdir": "/work"}


def _snippet(descriptor, snippet_id: str) -> str:
    return next(item.content for item in descriptor.snippets if item.id == snippet_id)


@pytest.fixture
def seeded_codex_prices(db):
    from datetime import date

    from pricing.lookup import invalidate
    from pricing.models import ModelPrice, TokenType

    rates = {
        TokenType.INPUT: 1_250_000,
        TokenType.OUTPUT: 10_000_000,
        TokenType.CACHE_READ: 125_000,
    }
    for token_type, price in rates.items():
        ModelPrice.objects.create(
            provider="openai",
            model=MODEL,
            token_type=token_type,
            usd_micros_per_million_tokens=price,
            valid_from=date(2025, 1, 1),
            source="test",
        )
    invalidate()
    return rates


def test_codex_end_to_end(
    codex_image, workspace, ingest_key, seeded_codex_prices, agent_dir, host_alias, capture, ch
):
    tenant, raw_key = ingest_key
    llm = FakeResponses(TOOL_ARGUMENTS)
    try:
        context = SetupContext(
            tenant_slug=tenant.slug,
            tenant_name=tenant.name,
            endpoint=f"http://{host_alias}:{capture.port}",
            ingest_key=raw_key,
            collect_local_repos=True,
            collect_unknown_repos=True,
        )
        descriptor = codex.build(context)
        otel_toml = _snippet(descriptor, "config-toml")

        codex_home = workspace.parent / "codexhome"
        codex_home.mkdir()
        # TOML tables run to the next `[section]` header, so the bare
        # `model_provider`/`model` keys must come *before* `otel_toml`'s own
        # `[otel]` table -- appended after, they silently become unknown
        # keys inside `[otel]` instead of new top-level ones, which is
        # exactly the failure this ordering avoids (found by running the
        # real, pinned CLI and observing it dial the default provider
        # instead of the fake one).
        config = (
            'model_provider = "fake"\n'
            + f'model = "{MODEL}"\n'
            + "\n[model_providers.fake]\n"
            + 'name = "fake"\n'
            + f'base_url = "http://{host_alias}:{llm.port}"\n'
            + 'env_key = "OPENAI_API_KEY"\n'
            + 'wire_api = "responses"\n'
            + "\n"
            + otel_toml
        )
        (codex_home / "config.toml").write_text(config)

        # The descriptor's own "hooks-json" snippet -- the same one
        # onboarding/agents/codex.py's setup flow renders for customers --
        # so a matcher drift like the `shell` -> `exec_command` rename this
        # test caught cannot resurface unnoticed.
        (codex_home / "hooks.json").write_text(_snippet(descriptor, "hooks-json"))

        env = {
            "OPENAI_API_KEY": "tokenomics-e2e-fake-key",
            "TOKENOMICS_ENDPOINT": f"http://{host_alias}:{capture.port}",
            "TOKENOMICS_TOKEN": raw_key,
            "GIT_AUTHOR_NAME": "Tokenomics E2E",
            "GIT_AUTHOR_EMAIL": "tokenomics-e2e@example.test",
            "GIT_COMMITTER_NAME": "Tokenomics E2E",
            "GIT_COMMITTER_EMAIL": "tokenomics-e2e@example.test",
        }
        mounts = [
            (str(agent_dir), "/opt/tokenomics", "ro"),
            (str(codex_home), "/home/agent/.codex", "rw"),
            (str(workspace), "/work", "rw"),
        ]
        command = (
            "cd /work && codex exec --skip-git-repo-check -s danger-full-access "
            f'--dangerously-bypass-hook-trust "{PROMPT}"; '
            "sleep 2; python3 /opt/tokenomics/hooks/cc_context.py --flush; sleep 1"
        )
        logs = run_agent(codex_image, command, env, mounts, timeout=180)

        assert len(llm.requests) == 2, logs
        assert (workspace / "notes.txt").read_text().strip() == MARKER, logs

        collected = replay(capture, tenant, raw_key, ch)
        # PROMPT only, not MARKER/"notes.txt": `log_user_prompt = false`
        # genuinely keeps the prompt off the wire (confirmed against the real
        # binary), but codex.tool_result's own `arguments`/`output`
        # attributes carry the full shell command and its stdout regardless
        # -- a real gap in decode.py's CONTENT_ATTRIBUTES this container test
        # found and test_otlp_dialects.py now pins as a known, tracked
        # failure (`test_codex_tool_result_leaks_arguments_and_output_xfail`)
        # rather than asserting a guarantee Codex does not actually give us.
        for record in collected:
            blob = json.dumps(record)
            assert PROMPT not in blob, f"prompt leaked into an event row: {blob}"
        for request in capture.by_path(LOGS_PATH):
            assert PROMPT.encode() not in request.body, f"prompt leaked to {request.path}"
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
        assert [row["tool"] for row in rows] == ["codex", "codex"]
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
            USAGE_TURN1["input_tokens_details"]["cached_tokens"],
            USAGE_TURN2["input_tokens_details"]["cached_tokens"],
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
                "cache_read": usage["input_tokens_details"]["cached_tokens"],
            }
            expected_micros, missing = cost_micros("openai", MODEL, tokens, on_date)
            assert not missing
            assert row["cost_usd_derived_micros"] == expected_micros
            assert row["cost_usd_derived_micros"] > 0

        # Session/branch attribution is not asserted here -- see the module
        # docstring's BLOCKED note and test_codex_hook_session_join_is_blocked
        # below. `session_id` is confirmed non-empty and consistent because
        # the dialect's own conversation.id -> session.id rename is what the
        # OTLP half of this join needs, independent of whether the hook's
        # half ever uploads anything.
        session_ids = {row["session_id"] for row in rows}
        assert len(session_ids) == 1
        assert session_ids.pop()
    finally:
        llm.stop()


def test_codex_hook_session_join_is_blocked(
    codex_image, workspace, ingest_key, agent_dir, host_alias, capture
):
    """Pins the exact, currently-unresolved blocker documented in this
    module's docstring: Codex's hooks execute, but in a sandbox with no
    observable filesystem access, so the git-context hook never uploads a
    session-context record at all.

    Not `xfail`: xfail implies a deterministic assertion failure worth
    tracking to a fix; this is "zero uploads happened; the CLI has no flag we
    found to change that", which reads better as a documented, explicit
    finding that a future Codex release -- or a different sandbox
    configuration -- should be re-checked against.
    """
    tenant, raw_key = ingest_key
    llm = FakeResponses({"cmd": "true", "workdir": "/work"})
    try:
        context = SetupContext(
            tenant_slug=tenant.slug,
            tenant_name=tenant.name,
            endpoint=f"http://{host_alias}:{capture.port}",
            ingest_key=raw_key,
        )
        (codex_home := workspace.parent / "codexhome_hookprobe").mkdir()
        descriptor = codex.build(context)
        (codex_home / "hooks.json").write_text(_snippet(descriptor, "hooks-json"))
        config = (
            'model_provider = "fake"\n'
            f'model = "{MODEL}"\n'
            "\n[model_providers.fake]\n"
            'name = "fake"\n'
            f'base_url = "http://{host_alias}:{llm.port}"\n'
            'env_key = "OPENAI_API_KEY"\n'
            'wire_api = "responses"\n'
            "\n" + _snippet(descriptor, "config-toml")
        )
        (codex_home / "config.toml").write_text(config)

        env = {
            "OPENAI_API_KEY": "tokenomics-e2e-fake-key",
            "TOKENOMICS_ENDPOINT": f"http://{host_alias}:{capture.port}",
            "TOKENOMICS_TOKEN": raw_key,
        }
        mounts = [
            (str(agent_dir), "/opt/tokenomics", "ro"),
            (str(codex_home), "/home/agent/.codex", "rw"),
            (str(workspace), "/work", "rw"),
        ]
        command = (
            "cd /work && codex exec --skip-git-repo-check -s danger-full-access "
            '--dangerously-bypass-hook-trust "say hello"; '
            "sleep 2; python3 /opt/tokenomics/hooks/cc_context.py --flush; sleep 1"
        )
        run_agent(codex_image, command, env, mounts, timeout=180)
    finally:
        llm.stop()

    assert capture.by_path(SESSION_CONTEXT_PATH) == [], (
        "if this now has requests, Codex's hook sandbox changed -- re-verify "
        "session/branch attribution in test_codex_end_to_end and remove this test"
    )
