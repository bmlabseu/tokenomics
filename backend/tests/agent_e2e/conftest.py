"""Fixtures shared by the dsh and Reasonix container tests.

These build and run the real, published agent CLIs in Docker against a fake
LLM and a fake Tokenomics backend (`fake_llm.py`, `capture.py`), then replay
whatever they actually sent through the real receiver, writer and hook
endpoint -- `otlp.views`, `otlp.management.commands.otlp_writer` and
`ingest.views` -- and assert on the ClickHouse and Postgres rows that come
out the other end. Mocking any of that would give false confidence about
exactly the things at risk: the SSE chunk shapes each harness's parser
accepts (`translate.ts`, `openai.go`), and the join between the hook's
session-context stream and the OTLP usage stream.

Everything here needs Docker; `docker_available` skips the whole module when
it is not reachable. The images themselves (`tokenomics-test-dsh`,
`tokenomics-test-reasonix`) are pinned, versioned test fixtures -- see
`backend/tests/containers/*/Dockerfile` -- built on demand unless
`TOKENOMICS_DSH_IMAGE` / `TOKENOMICS_REASONIX_IMAGE` name an image already built
elsewhere (the CI job that builds them once and hands the tag down).
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import uuid
from pathlib import Path

import docker
import docker.errors
import pytest
from asgiref.sync import async_to_sync
from testcontainers.core.container import DockerContainer
from testcontainers.core.image import DockerImage

from tests.agent_e2e.capture import LOGS_PATH, SESSION_CONTEXT_PATH, TRACES_PATH, Capture

REPO_ROOT = Path(__file__).resolve().parents[3]
CONTAINERS_DIR = REPO_ROOT / "backend" / "tests" / "containers"

DSH_DEFAULT_TAG = "tokenomics-test-dsh:0.1.1-rc.2"
REASONIX_DEFAULT_TAG = "tokenomics-test-reasonix:1.31.4"
CLAUDE_CODE_DEFAULT_TAG = "tokenomics-test-claude-code:2.1.247"
CODEX_DEFAULT_TAG = "tokenomics-test-codex:0.150.1"
GEMINI_CLI_DEFAULT_TAG = "tokenomics-test-gemini-cli:0.57.0"
GOOSE_DEFAULT_TAG = "tokenomics-test-goose:1.48.0"
KIMI_CLI_DEFAULT_TAG = "tokenomics-test-kimi-cli:1.49.0"

# The name Docker Desktop already resolves on macOS; the extra host entry
# below is what makes the same name resolve on a Linux CI runner, where it is
# not built in.
HOST_ALIAS = "host.docker.internal"
EXTRA_HOSTS = {HOST_ALIAS: "host-gateway"}


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture(scope="session")
def docker_available():
    try:
        client = docker.from_env()
        client.ping()
    except Exception as exc:
        pytest.skip(f"Docker is not available: {exc}")
    return True


def _ensure_image(
    env_var: str, default_tag: str, context_dir: Path, version_env: str, version_arg: str
) -> str:
    """The tag to run: an explicit override, or the pinned default built on demand.

    `docker_available` has already run by the time a fixture using this is
    resolved, so a Docker daemon is assumed reachable here.
    """
    override = os.environ.get(env_var)
    if override:
        return override

    client = docker.from_env()
    try:
        client.images.get(default_tag)
        return default_tag
    except docker.errors.ImageNotFound:
        pass

    build_args = {}
    version = os.environ.get(version_env)
    if version:
        build_args[version_arg] = version
    DockerImage(path=str(context_dir), tag=default_tag, buildargs=build_args or None).build()
    return default_tag


@pytest.fixture(scope="session")
def dsh_image(docker_available):
    return _ensure_image(
        "TOKENOMICS_DSH_IMAGE",
        DSH_DEFAULT_TAG,
        CONTAINERS_DIR / "dsh",
        "TOKENOMICS_DSH_VERSION",
        "DSH_VERSION",
    )


@pytest.fixture(scope="session")
def reasonix_image(docker_available):
    return _ensure_image(
        "TOKENOMICS_REASONIX_IMAGE",
        REASONIX_DEFAULT_TAG,
        CONTAINERS_DIR / "reasonix",
        "TOKENOMICS_REASONIX_VERSION",
        "REASONIX_VERSION",
    )


@pytest.fixture(scope="session")
def claude_code_image(docker_available):
    return _ensure_image(
        "TOKENOMICS_CLAUDE_CODE_IMAGE",
        CLAUDE_CODE_DEFAULT_TAG,
        CONTAINERS_DIR / "claude_code",
        "TOKENOMICS_CLAUDE_CODE_VERSION",
        "CLAUDE_CODE_VERSION",
    )


@pytest.fixture(scope="session")
def codex_image(docker_available):
    return _ensure_image(
        "TOKENOMICS_CODEX_IMAGE",
        CODEX_DEFAULT_TAG,
        CONTAINERS_DIR / "codex",
        "TOKENOMICS_CODEX_VERSION",
        "CODEX_VERSION",
    )


@pytest.fixture(scope="session")
def gemini_cli_image(docker_available):
    return _ensure_image(
        "TOKENOMICS_GEMINI_CLI_IMAGE",
        GEMINI_CLI_DEFAULT_TAG,
        CONTAINERS_DIR / "gemini_cli",
        "TOKENOMICS_GEMINI_CLI_VERSION",
        "GEMINI_CLI_VERSION",
    )


@pytest.fixture(scope="session")
def goose_image(docker_available):
    return _ensure_image(
        "TOKENOMICS_GOOSE_IMAGE",
        GOOSE_DEFAULT_TAG,
        CONTAINERS_DIR / "goose",
        "TOKENOMICS_GOOSE_VERSION",
        "GOOSE_VERSION",
    )


@pytest.fixture(scope="session")
def kimi_cli_image(docker_available):
    return _ensure_image(
        "TOKENOMICS_KIMI_CLI_IMAGE",
        KIMI_CLI_DEFAULT_TAG,
        CONTAINERS_DIR / "kimi_cli",
        "TOKENOMICS_KIMI_CLI_VERSION",
        "KIMI_CLI_VERSION",
    )


@pytest.fixture
def workspace(tmp_path) -> Path:
    """A git repo on `feature/tokenomics-e2e`, with a remote so it is not `local`.

    A repo with no remote is keyed `rootcommit:<sha>` and is withheld from
    Postgres unless the tenant's policy sets `collect_local_repos` -- see
    `vcs.scoping.RepoScope.allows`. Giving it a remote makes it an "unknown"
    repository instead, which the default policy already lets through (nobody
    has named an owner or pattern yet, so nothing is enforced), so the test
    does not have to reach into policy internals to see its own session land.
    """
    work = tmp_path / "work"
    work.mkdir()
    git(work, "init", "-q", ".")
    git(work, "config", "user.email", "tokenomics-e2e@example.test")
    git(work, "config", "user.name", "Tokenomics E2E")
    git(work, "remote", "add", "origin", "https://github.com/tokenomics-e2e/test-repo.git")
    (work / "README.md").write_text("tokenomics e2e fixture repo\n")
    git(work, "add", "-A")
    git(work, "commit", "-qm", "init")
    git(work, "checkout", "-qb", "feature/tokenomics-e2e")
    return work


@pytest.fixture
def ingest_key(make_tenant):
    from tenants.models import IngestKey

    tenant = make_tenant(
        f"tokenomics-e2e-{uuid.uuid4().hex[:10]}",
        collect_local_repos=True,
        collect_unknown_repos=True,
    )
    _, raw = IngestKey.issue(tenant, "agent-e2e")
    return tenant, raw


@pytest.fixture
def seeded_prices(db):
    """DeepSeek prices for `deepseek-v4-flash*`, the model the fake LLM claims.

    Mirrors `test_writer_enrichment.py::seeded_deepseek_prices`: no REASONING
    row, because the real DeepSeek price sheet does not publish one and
    `reasoning_billed_in_output` is what keeps that from marking the row
    incomplete.
    """
    from datetime import date

    from pricing.lookup import invalidate
    from pricing.models import ModelPrice, TokenType

    rates = {
        TokenType.INPUT: 300_000,
        TokenType.OUTPUT: 1_200_000,
        TokenType.CACHE_READ: 30_000,
        TokenType.CACHE_CREATION: 375_000,
    }
    for token_type, price in rates.items():
        ModelPrice.objects.create(
            provider="deepseek",
            model="deepseek-v4-flash*",
            token_type=token_type,
            usd_micros_per_million_tokens=price,
            valid_from=date(2025, 1, 1),
            source="test",
        )
    # Goose reports provider "openai" on its usage spans, so its e2e needs a
    # model the openai book prices; every other agent claims deepseek.
    openai_rates = {
        TokenType.INPUT: 1_250_000,
        TokenType.OUTPUT: 10_000_000,
        TokenType.CACHE_READ: 125_000,
        TokenType.CACHE_CREATION: 1_562_500,
    }
    for token_type, price in openai_rates.items():
        ModelPrice.objects.create(
            provider="openai",
            model="gpt-5.5*",
            token_type=token_type,
            usd_micros_per_million_tokens=price,
            valid_from=date(2025, 1, 1),
            source="test",
        )
    invalidate()
    return rates


@pytest.fixture
def agent_dir() -> Path:
    return REPO_ROOT / "agent"


@pytest.fixture
def host_alias() -> str:
    return HOST_ALIAS


@pytest.fixture
def capture():
    cap = Capture()
    cap.start()
    try:
        yield cap
    finally:
        cap.stop()


def run_agent(
    image: str,
    command: str,
    env: dict[str, str],
    mounts: list[tuple[str, str, str]],
    timeout: int = 180,
) -> str:
    """Run one container to completion and return its combined logs.

    `mounts` is `(host_path, container_path, mode)`. Raises `AssertionError`
    with the container's logs attached on a non-zero exit or a timeout, so a
    failure in CI is diagnosable from the test output alone.
    """
    container = DockerContainer(image)
    for host_path, container_path, mode in mounts:
        # On a GitHub runner a bind mount keeps the host uid, and the images'
        # `agent` user is a different one -- the containers then cannot write
        # their own mounted homes/workspaces. Locally (Docker Desktop) mounts
        # are uid-transparent, which is why this never bit a laptop run.
        if mode == "rw":
            path = Path(host_path)
            for item in [path, *path.rglob("*")]:
                with contextlib.suppress(OSError):
                    item.chmod(0o777)
        container.with_volume_mapping(str(host_path), container_path, mode=mode)
    for key, value in env.items():
        container.with_env(key, value)
    container.with_command(["sh", "-c", command])
    container.with_kwargs(extra_hosts=dict(EXTRA_HOSTS))

    container.start()
    try:
        wrapped = container.get_wrapped_container()
        try:
            result = wrapped.wait(timeout=timeout)
        except Exception as exc:
            stdout, stderr = container.get_logs()
            raise AssertionError(
                f"{image} did not exit within {timeout}s ({exc})\n"
                f"--- stdout ---\n{stdout.decode(errors='replace')}\n"
                f"--- stderr ---\n{stderr.decode(errors='replace')}"
            ) from exc

        status_code = result.get("StatusCode", -1) if isinstance(result, dict) else result
        stdout, stderr = container.get_logs()
        logs = stdout.decode(errors="replace") + stderr.decode(errors="replace")
        if status_code != 0:
            raise AssertionError(f"{image} exited {status_code}\n--- logs ---\n{logs}")
        return logs
    finally:
        try:
            container.stop()
        except Exception:  # noqa: S110 -- best-effort cleanup after the assertion above
            pass


def replay(capture: Capture, tenant, raw_key: str, ch) -> list[dict]:
    """Feed everything the agent sent through the real receiver and writer.

    Returns the decoded OTLP event rows (post-`enrich_event`, pre-insert) for
    any assertion that wants to look at them without a round trip through
    ClickHouse.
    """
    from django.test import AsyncClient, Client

    from otlp import queue as otlp_queue
    from otlp.management.commands.otlp_writer import EVENT_COLUMNS, Command

    collected: list[dict] = []

    async def fake_publish(stream, records):
        collected.extend(records)
        return len(records)

    original_publish = otlp_queue.publish
    otlp_queue.publish = fake_publish
    try:
        for record in capture.by_path(LOGS_PATH):
            headers = {"authorization": f"Bearer {raw_key}"}
            if record.content_encoding:
                headers["content-encoding"] = record.content_encoding
            response = async_to_sync(AsyncClient().post)(
                LOGS_PATH,
                data=record.body,
                content_type=record.content_type,
                headers=headers,
            )
            assert response.status_code == 200, response.content
        # Traces go through the same receiver: since the span dialect landed,
        # a usage-bearing span decodes to canonical events exactly like a log
        # record does, and an agent whose cost rides on spans (Goose) needs
        # this leg replayed or its facts never exist.
        for record in capture.by_path(TRACES_PATH):
            headers = {"authorization": f"Bearer {raw_key}"}
            if record.content_encoding:
                headers["content-encoding"] = record.content_encoding
            response = async_to_sync(AsyncClient().post)(
                TRACES_PATH,
                data=record.body,
                content_type=record.content_type,
                headers=headers,
            )
            assert response.status_code == 200, response.content
    finally:
        otlp_queue.publish = original_publish

    django_client = Client()
    for record in capture.by_path(SESSION_CONTEXT_PATH):
        response = django_client.post(
            SESSION_CONTEXT_PATH,
            data=record.body,
            content_type=record.content_type,
            headers={"authorization": f"Bearer {raw_key}"},
        )
        assert 200 <= response.status_code < 300, response.content

    rows = [Command._event_row(dict(row)) for row in collected]
    if rows:
        ch.insert("event_raw", rows, EVENT_COLUMNS)
    return collected
