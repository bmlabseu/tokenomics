"""Container end-to-end test for Kimi CLI.

Runs the real, published Kimi CLI (pip package `kimi-cli`) in Docker against
a fake OpenAI-compatible LLM (`fake_llm.py`) and a fake Tokenomics backend
(`capture.py`), then replays whatever the Tokenomics sidecar
(`agent/adapters/kimi-cli-tokenomics/`) and the `cc_context.py` hook actually sent
through the real receiver, writer and hook endpoint.

Kimi CLI has no OpenTelemetry and no hook payload carrying token usage --
that only exists in the `wire.jsonl` transcript Kimi CLI already writes to
disk, so the risk this test is actually pinning is the sidecar's read side:
`_wire_file_path`'s hash must match the one Kimi CLI computes internally
(`src/kimi_cli/metadata.py::WorkDirMeta.sessions_dir`) for the *exact* `cwd`
string the `Stop`/`SessionEnd` hook reports, `_resolve_model_and_provider`'s
config.toml parsing, and the join between the sidecar's `session.id` and the
hook's `session_id`.

One deliberate departure from a bare-minimum fake config: the provider type
is `kimi` (Moonshot's own native provider, which speaks the same
chat-completions wire shape via the `openai` SDK client pointed at a
different base_url -- confirmed against the real package, not assumed), not
a BYOK `openai_legacy` entry, so this exercises the path an actual Kimi CLI
user takes and prices against `PROVIDER_BY_TOOL`'s real default ("moonshot")
rather than a hypothetical one.

`cwd` matters more here than for any other agent in this directory: Kimi
CLI's own `Stop` hook reports `str(Path.cwd())`, the OS-resolved process
directory, which only equals the string used to build the session's
`wire.jsonl` path when Kimi CLI is invoked with no `--work-dir` override
(discovered by hand -- on a machine where the launch directory is itself a
symlink, `KaosPath.cwd()`'s resolution and the raw `-w` argument diverge).
This test invokes Kimi CLI exactly the way the onboarding descriptor's own
verify command does: from inside the target directory, no `-w` flag.

Needs Docker. See `conftest.py`'s module docstring for how `agent_container`
is kept out of a default `make test` run.

This test used to flake under a loaded machine (the "no interval recorded
for feature/tokenomics-e2e" failure), and chasing it down turned up two real,
independent bugs in `agent/hooks/cc_context.py` rather than one this suite
should have papered over with a retry:

  * Kimi CLI's hook engine dispatches every hook for one event in parallel
    (`asyncio.gather`, `src/kimi_cli/hooks/engine.py`) and dispatches
    `PostToolUse` fire-and-forget on top of that, which bursts several
    `cc_context.py`/`git` subprocesses at once against the same worktree.
    Fixed by serialising the git-resolution section per repository with an
    advisory file lock (`_repo_git_lock`), on top of `flush()`'s
    read-then-unlink race fix (`test_hook_spool_flush.py`) and the raised
    `GIT_TIMEOUT_S` (2.0s -> 3.0s) from the same investigation.
  * The actual proximate cause, found only by instrumenting a real
    container run's `git` calls with timing and results: a bind-mounted
    worktree owned by a different uid than the container's user trips git's
    own "detected dubious ownership" refusal on the *first* call of a fresh
    session, and -- unhandled -- that refusal is identical and permanent for
    the rest of the session's `git` calls, not occasional. This has nothing
    to do with `GIT_TIMEOUT_S` or concurrency: it fails in milliseconds, not
    by timing out. `_git` now applies git's own documented remedy (`git
    config --global --add safe.directory <path>`, the exact path taken from
    git's own error text) once per offending path per process and retries
    the call that tripped it -- see `_trust_and_retry` and
    `test_hook_git_safe_directory.py`. This is also the more realistic
    failure mode for a real developer: a dev container, a repo cloned as
    root and run as another user, some CI runners.

Both fixes verified against the real binary: `for i in 1 2 3 4 5; do pytest
... test_kimi_cli_container.py; done` was flaking roughly 1 in 5 runs before
either fix and passed 5/5 (and separately 8/8 with debug instrumentation
attached) after both landed. `agent-containers` in `.github/workflows/
ci.yml` still runs the whole job `continue-on-error: true`, since a
real-vendor container test can always find a third thing -- not because
either of these two is expected to still flake.
"""

from __future__ import annotations

import json

import pytest

from onboarding.agent_configs import kimi_cli_hooks_toml
from pricing.lookup import cost_micros
from tests import test_analytics_clickhouse as _ch_harness
from tests.agent_e2e.capture import LOGS_PATH, SESSION_CONTEXT_PATH
from tests.agent_e2e.conftest import replay, run_agent
from tests.agent_e2e.fake_llm import MARKER, MODEL, PROMPT, USAGE_TURN1, USAGE_TURN2, FakeLLM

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

PROVIDER_NAME = "moonshot"
TOOL_NAME = "WriteFile"
TOOL_ARGUMENTS = {"path": "notes.txt", "content": f"{MARKER}\n"}

INSTALL_DIR = "/opt/tokenomics"
HOOK_PATH = f"{INSTALL_DIR}/hooks/cc_context.py"
SIDECAR_PATH = f"{INSTALL_DIR}/adapters/kimi-cli-tokenomics/bin/tokenomics-kimi-cli-sidecar.py"

EXPECTED_INPUT_TOKENS = [
    USAGE_TURN1["prompt_tokens"] - USAGE_TURN1["prompt_cache_hit_tokens"],
    USAGE_TURN2["prompt_tokens"] - USAGE_TURN2["prompt_cache_hit_tokens"],
]
EXPECTED_CACHE_READ_TOKENS = [
    USAGE_TURN1["prompt_cache_hit_tokens"],
    USAGE_TURN2["prompt_cache_hit_tokens"],
]
EXPECTED_OUTPUT_TOKENS = [USAGE_TURN1["completion_tokens"], USAGE_TURN2["completion_tokens"]]


@pytest.fixture
def seeded_moonshot_prices(db):
    """Kimi CLI's own default provider, priced -- see `seeded_prices` in
    `conftest.py` (deepseek) for the sibling fixture dsh/Reasonix use.
    """
    from datetime import date

    from pricing.lookup import invalidate
    from pricing.models import ModelPrice, TokenType

    rates = {
        TokenType.INPUT: 300_000,
        TokenType.OUTPUT: 1_200_000,
        TokenType.CACHE_READ: 30_000,
    }
    for token_type, price in rates.items():
        ModelPrice.objects.create(
            provider=PROVIDER_NAME,
            model=MODEL,
            token_type=token_type,
            usd_micros_per_million_tokens=price,
            valid_from=date(2025, 1, 1),
            source="test",
        )
    invalidate()
    return rates


def _config_toml(llm_port: int, host_alias: str) -> str:
    provider_section = f"""\
default_model = "fake"

[providers.fake]
type = "kimi"
base_url = "http://{host_alias}:{llm_port}/v1"
api_key = "x"

[models.fake]
provider = "fake"
model = "{MODEL}"
max_context_size = 128000
"""
    return provider_section + "\n" + kimi_cli_hooks_toml(HOOK_PATH, SIDECAR_PATH)


def test_kimi_cli_end_to_end(
    kimi_cli_image,
    workspace,
    ingest_key,
    seeded_moonshot_prices,
    agent_dir,
    host_alias,
    capture,
    ch,
):
    tenant, raw_key = ingest_key
    llm = FakeLLM(TOOL_NAME, TOOL_ARGUMENTS)
    try:
        kimi_home = workspace.parent / "kimihome"
        kimi_home.mkdir()
        (kimi_home / "config.toml").write_text(_config_toml(llm.port, host_alias))

        env = {
            "HOME": "/home/agent",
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
            (str(kimi_home), "/home/agent/.kimi", "rw"),
        ]
        # No --work-dir: Kimi CLI's Stop hook reports str(Path.cwd()), which
        # only matches the path it hashes for wire.jsonl's own location when
        # the process cwd is the target directory itself -- see the module
        # docstring.
        # A generous settle window: kimi-cli's hook engine runs every hook for
        # one event in parallel (asyncio.gather) rather than sequentially, so
        # several cc_context.py/sidecar subprocesses can be starting at once
        # under a loaded CI runner -- worth the wall-clock cost here to keep
        # the test reading a real, settled state rather than a mid-flight one.
        command = (
            f'kimi --print --yolo -p "{PROMPT}"; sleep 5; python3 {HOOK_PATH} --flush; sleep 2'
        )
        logs = run_agent(kimi_cli_image, command, env, mounts, timeout=180)

        assert len(llm.requests) == 2, logs
        assert (workspace / "notes.txt").read_text().strip() == MARKER, logs

        collected = replay(capture, tenant, raw_key, ch)
        # Neither the sidecar's wire.jsonl-derived stream nor the hook's own
        # stream may ever carry prompt text, tool output, or the edited path.
        for record in collected:
            blob = json.dumps(record)
            for needle in (PROMPT, MARKER, "notes.txt"):
                assert needle not in blob, f"{needle!r} leaked into an event row: {blob}"
        for request in capture.by_path(LOGS_PATH):
            body = request.body.decode("utf-8", errors="replace")
            for needle in (PROMPT, MARKER, "notes.txt"):
                assert needle not in body, f"{needle!r} leaked to {request.path}: {body}"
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
        assert [row["tool"] for row in rows] == ["kimi_cli", "kimi_cli"]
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

        from ingest.models import Session

        session = Session.objects.get(tenant=tenant, tool="kimi_cli")
        assert session.session_id == session_id, (
            "the hook's session id must equal the sidecar's wire.jsonl-derived session id "
            "-- this is the join the whole per-PR attribution claim rests on"
        )
        interval = session.intervals.filter(branch="feature/tokenomics-e2e").first()
        assert interval is not None, f"no interval recorded for feature/tokenomics-e2e\n{logs}"
    finally:
        llm.stop()
