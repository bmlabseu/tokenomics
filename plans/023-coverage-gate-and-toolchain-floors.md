# Plan 023: The coverage gate covers the auth and ingest boundaries, the SPA's dependencies are watched, and the Python floor matches what actually runs

> **Executor instructions**: Follow this plan step by step. Run every
> verification command and confirm the expected result before moving to the
> next step. If anything in the "STOP conditions" section occurs, stop and
> report — do not improvise. When done, update the status row for this plan
> in `plans/README.md` — unless a reviewer dispatched you and told you they
> maintain the index.
>
> **Drift check (run first)**: `git diff --stat 2769e24..HEAD -- .github/workflows/ci.yml .github/dependabot.yml pyproject.toml backend/config/settings/test.py backend/tests/conftest.py Makefile Dockerfile`
> If any in-scope file changed since this plan was written, compare the
> "Current state" excerpts against the live code before proceeding; on a
> mismatch, treat it as a STOP condition.

## Status

- **Priority**: P2
- **Effort**: S
- **Risk**: LOW — CI configuration, one settings default, one conftest probe; no product code
- **Depends on**: none
- **Category**: tests / dx
- **Planned at**: commit `2769e24`, 2026-08-27

## Why this matters

Four small gaps in the safety net, each cheap:

1. The 70 % coverage gate measures six apps and not `accounts`, `ingest`,
   `onboarding`, `connectors`, `pricing`, `focus` — the authentication and
   ingest boundaries are exactly the code whose tests must not rot, and a
   single global number lets a well-covered `analytics` mask a thin app.
2. `web/` has a `pnpm-lock.yaml` and no Dependabot ecosystem; it is one to
   three majors behind on every toolchain package, and the longer the drift
   the more coupled the eventual jump.
3. `pyproject.toml` declares `requires-python = ">=3.12"` and ruff targets
   `py312`, while CI and the Docker image run 3.14. Nothing ever runs on
   3.12, so the floor is an unverified promise, and the ruff target
   suppresses modernisations the runtime supports.
4. `backend/config/settings/test.py` defaults `DATABASE_URL` and `REDIS_URL`
   but not `CLICKHOUSE_HOST`, so a direct `pytest` run (not via `make`) falls
   back to the compose hostname `clickhouse`, the ClickHouse-marked tests
   skip silently and unmarked ones that reach ClickHouse fail for an
   unrelated reason. CI protects itself with an explicit reachability probe
   that host runs do not have.

## Current state

The gate (`.github/workflows/ci.yml:112-113`):

```yaml
      - name: Test
        run: pytest backend/tests -q -m "not agent_container" --cov=analytics --cov=otlp --cov=attribution --cov=identity --cov=tenants --cov=vcs --cov-report=term-missing --cov-fail-under=70
```

CI's ClickHouse probe (`.github/workflows/ci.yml:86-97`):

```yaml
      # The clickhouse-marked tests fall back to skipping when no server is
      # reachable, so an unreachable service would pass silently. Fail loudly.
      - name: ClickHouse service is reachable
        run: |
          python - <<'PY'
          import clickhouse_connect
          clickhouse_connect.get_client(
              host="localhost", port=8123, username="tokenomics", password="tokenomics",
              database="default",
          ).command("SELECT 1")
          PY
```

Dependabot (`.github/dependabot.yml`) — three ecosystems, no npm/pnpm:

```yaml
updates:
  - package-ecosystem: pip
    directory: /
    schedule:
      interval: weekly
    open-pull-requests-limit: 5
    groups:
      dev-tooling:
        patterns: ["ruff", "mypy", "pytest*", "*-stubs", "types-*", "testcontainers", "factory-boy"]
      django:
        patterns: ["django", "django-*", "djangorestframework*", "drf-*"]
    labels: [dependencies]

  - package-ecosystem: github-actions
    …
  - package-ecosystem: docker
    …
```

`web/` uses pnpm (`web/package.json:44` `"packageManager": "pnpm@11.21.0"`, `web/pnpm-lock.yaml` present, no `package-lock.json`). `npm outdated` in `web/` on 2026-08-27 (read-only; `npm` reports against the manifest):

```
Package                 Current   Wanted   Latest
@eslint/js               9.39.5   9.39.5   10.0.1
@types/node             22.20.1  22.20.1   26.3.0
@vitejs/plugin-vue        5.2.4    5.2.4    6.0.8
echarts                   5.6.0    5.6.0    6.1.0
eslint                   9.39.5   9.39.5   10.9.1
eslint-config-prettier    9.1.2    9.1.2   10.1.8
eslint-plugin-vue        9.33.0   9.33.0  10.10.0
happy-dom               15.11.7  15.11.7  20.11.6
pinia                     2.3.1    2.3.1    4.0.3
typescript                5.7.3    5.7.3    7.0.2
vite                      6.4.3    6.4.3    8.2.2
vitest                    3.2.7    3.2.7   4.1.11
vue-echarts               7.0.3    7.0.3    8.1.0
vue-router                4.6.4    4.6.4    5.2.0
vue-tsc                  2.2.12   2.2.12   3.3.11
```

Python floors — `pyproject.toml:16` `requires-python = ">=3.12"`; `pyproject.toml:77-79`:

```toml
[tool.ruff]
line-length = 100
target-version = "py312"
```

versus `.github/workflows/ci.yml:16` `PYTHON_VERSION: "3.14"` and `Dockerfile:3` `FROM python:3.14-slim AS base`. `make venv` (`Makefile:37-40`) is `python3 -m venv .venv` with no version check.

Test settings (`backend/config/settings/test.py:1-8`):

```python
"""Test settings."""

import os

os.environ.setdefault("DJANGO_SECRET_KEY", "test-only-not-a-real-secret")
os.environ.setdefault("DATABASE_URL", "postgres://tokenomics:tokenomics@localhost:5432/tokenomics_test")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/1")

from .base import *
```

and the base default it falls through to (`backend/config/settings/base.py:167-171`):

```python
CLICKHOUSE_HOST = env("CLICKHOUSE_HOST", default="clickhouse")
CLICKHOUSE_PORT = env.int("CLICKHOUSE_PORT", default=8123)
CLICKHOUSE_USER = env("CLICKHOUSE_USER", default="tokenomics")
CLICKHOUSE_PASSWORD = env("CLICKHOUSE_PASSWORD", default="")
CLICKHOUSE_DATABASE = env("CLICKHOUSE_DATABASE", default="tokenomics")
```

The Makefile *does* export host values for its own targets (`Makefile:21-29`: `export CLICKHOUSE_HOST ?= localhost`, `CLICKHOUSE_USER ?= tokenomics`, `CLICKHOUSE_PASSWORD ?= tokenomics`), so `make test` is fine; the gap is only direct `pytest`/`manage.py` invocations. The skip lives in `backend/tests/test_analytics_clickhouse.py` (`pytest.skip(f"These tests need a real ClickHouse ({exc})")` around line 110). The shared fixtures file is `backend/tests/conftest.py` (Postgres-only fixtures: `make_tenant`, `make_user`, `make_member`, `tenant_a`, `tenant_b`).

Repo conventions: comments explain why; commit subjects like `ci: add coverage gate and end-to-end OTLP smoke`; **no AI attribution trailers**.

## Commands you will need

| Purpose | Command | Expected on success |
|---|---|---|
| Measure coverage per app | `DATABASE_URL=postgres://tokenomics:tokenomics@localhost:5432/tokenomics_test REDIS_URL=redis://localhost:6379/1 CLICKHOUSE_HOST=localhost CLICKHOUSE_USER=tokenomics CLICKHOUSE_PASSWORD=tokenomics .venv/bin/pytest backend/tests -q -m "not agent_container" --cov=accounts --cov=ingest --cov=onboarding --cov=connectors --cov=pricing --cov=focus --cov=analytics --cov=otlp --cov=attribution --cov=identity --cov=tenants --cov=vcs --cov-report=term` | a per-package table |
| Backend suite | `make test` | `N passed` |
| Lint | `make lint` | `All checks passed!` |
| Validate workflow YAML | `python3 -c "import yaml; yaml.safe_load(open('.github/workflows/ci.yml')); yaml.safe_load(open('.github/dependabot.yml')); print('ok')"` (PyYAML is available system-wide; if not, `ruby -ryaml -e 'YAML.load_file(".github/workflows/ci.yml")'`) | `ok` |
| Direct pytest without env | `.venv/bin/pytest backend/tests/test_analytics_clickhouse.py -q -rs` | after Step 4: passes (services up) or a clear "ClickHouse not reachable at localhost:8123; run `make up`" error — never a silent skip |

## Scope

**In scope**:
- `.github/workflows/ci.yml` (the `test` job's pytest line only)
- `.github/dependabot.yml`
- `pyproject.toml` (`requires-python`, `[tool.ruff] target-version`, a new `[tool.coverage.report]` block)
- `backend/config/settings/test.py`
- `backend/tests/conftest.py` (reachability probe)
- `Makefile` (`venv` target: version guard)
- `plans/README.md`

**Out of scope** (do NOT touch):
- Actually upgrading any `web/` dependency — this plan wires the watcher and documents batches; the majors are a separate, coupled effort.
- `Dockerfile`, `docker-compose*.yml`.
- Any test file's assertions; any product code.
- `backend/tests/test_analytics_clickhouse.py` — keep its skip for the genuinely-no-Docker case; the probe in Step 4 runs *before* it and only when a host is configured.

## Git workflow

- Branch: `advisor/023-coverage-gate-and-toolchain-floors`
- Commits: `ci: measure coverage on the auth and ingest boundaries`, `ci: watch the SPA's dependencies`, `build: pin the Python floor to what runs`, `test: fail loudly when ClickHouse is unreachable on a host run`
- No AI attribution trailers. Do NOT push or open a PR unless instructed.

## Steps

### Step 1: Measure before gating

Run the per-app coverage command from "Commands". Record the `TOTAL` and each
package's percentage in your report. Do not change anything yet.

**Verify**: the command exits 0 (no `--cov-fail-under` was passed) and prints a table with twelve package rows.

### Step 2: Widen the gate and add per-package floors

Edit `.github/workflows/ci.yml:113` to add `--cov=accounts --cov=ingest --cov=onboarding --cov=connectors --cov=pricing --cov=focus` (keep the existing six and `--cov-fail-under=70`). If the new TOTAL from Step 1 is below 70, set `--cov-fail-under` to `floor(TOTAL) - 2` and say so in the commit body — the point is a ratchet that cannot go down, not an aspirational number.

Add to `pyproject.toml`:

```toml
[tool.coverage.run]
source = ["backend"]
omit = ["backend/*/migrations/*", "backend/tests/*", "backend/manage.py", "backend/config/*"]

[tool.coverage.report]
skip_covered = false
show_missing = true
# Per-package floors are enforced by the CI step; this keeps the report
# readable and excludes what is not ours to cover.
```

(pytest-cov's `--cov-fail-under` is a single global floor. For per-package
floors, add one more CI step after the test that reads `coverage.json`:
`coverage json -o coverage.json` then a 15-line Python check asserting each
of `accounts`, `ingest`, `otlp`, `vcs`, `attribution` ≥ its measured value − 2.
Put the thresholds in a small dict in the step, with a comment that they are
ratchets: raise, never lower.)

**Verify**: the YAML validator prints `ok`; running the widened pytest command locally exits 0 with the chosen floor.

### Step 3: Dependabot for `web/`

Append to `.github/dependabot.yml`:

```yaml
  - package-ecosystem: npm            # Dependabot's name for the npm registry; it reads pnpm-lock.yaml
    directory: /web
    schedule:
      interval: weekly
    open-pull-requests-limit: 5
    groups:
      # Coupled majors move together or not at all: typescript <-> vue-tsc <->
      # typescript-eslint, and vite <-> vitest <-> @vitejs/plugin-vue. Grouping
      # keeps a half-upgraded toolchain from ever reaching a PR.
      lint-tooling:
        patterns: ["eslint*", "@eslint/*", "typescript-eslint", "prettier*", "eslint-config-*", "eslint-plugin-*"]
      build-test-tooling:
        patterns: ["vite", "vitest", "@vitejs/*", "vue-tsc", "typescript", "happy-dom", "@types/*"]
      vue-runtime:
        patterns: ["vue", "vue-router", "pinia", "@tanstack/*", "reka-ui"]
      charts:
        patterns: ["echarts", "vue-echarts"]
    labels: [dependencies, web]
```

Add a comment at the top of the file noting the recommended order for the
first majors: lint-tooling → build-test-tooling → vue-runtime → charts, one
batch per PR, each gated by `make web-check`.

**Verify**: YAML validator `ok`; `grep -n "directory: /web" .github/dependabot.yml` → 1 hit.

### Step 4: Python floor and `make venv` guard

Set `requires-python = ">=3.14"` and `target-version = "py314"` in
`pyproject.toml`. Run `make lint`: ruff's `UP` rules may now flag
modernisations (e.g. `typing.Optional` → `X | None`, `datetime.UTC`). If it
flags more than ~20 sites, **do not** fix them in this plan — set
`target-version = "py313"` instead and note the count; otherwise apply
`ruff check --fix` and commit the mechanical changes in their own commit
(`style: apply py314 modernisations`).

In `Makefile`, change the `venv` target to:

```make
venv: ## Create the virtualenv and install dependencies
	@python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 14) else 1)' \
		|| { echo "Tokenomics needs Python 3.14+ (found $$(python3 --version)); see pyproject.toml"; exit 1; }
	python3 -m venv .venv
	./.venv/bin/pip install -q -e ".[dev]"
```

(Match the floor you set in `pyproject.toml`.)

**Verify**: `make lint` → clean; `python3 -c 'import tomllib;print(tomllib.load(open("pyproject.toml","rb"))["project"]["requires-python"])'` → `>=3.14`; `make venv` on this machine succeeds (its Python is 3.14 — `python3 --version`).

### Step 5: ClickHouse default and reachability probe for host runs

Add to `backend/config/settings/test.py` after the `REDIS_URL` line:

```python
# The base default is the compose service name, which does not resolve on a
# host. `make test` exports localhost; a bare `pytest` did not, so the
# clickhouse-marked tests skipped in silence and the unmarked ones that reach
# ClickHouse failed on DNS rather than on what they test.
os.environ.setdefault("CLICKHOUSE_HOST", "localhost")
os.environ.setdefault("CLICKHOUSE_USER", "tokenomics")
os.environ.setdefault("CLICKHOUSE_PASSWORD", "tokenomics")
```

Add to `backend/tests/conftest.py` a session-scoped autouse fixture that
mirrors CI's probe but fails loudly *only when a host is configured and not
reachable*:

```python
@pytest.fixture(scope="session", autouse=True)
def _clickhouse_reachable():
    """Fail the session, not skip it, when ClickHouse is configured but down.

    CI has the same check as a workflow step; a host run had nothing, so
    `make up` forgotten meant a green run that tested none of the ClickHouse
    paths. Only the explicit opt-out below yields the old skip behaviour.
    """
    import os
    if os.environ.get("TOKENOMICS_TESTS_NO_CLICKHOUSE"):
        return
    import clickhouse_connect
    from django.conf import settings
    try:
        clickhouse_connect.get_client(
            host=settings.CLICKHOUSE_HOST, port=settings.CLICKHOUSE_PORT,
            username=settings.CLICKHOUSE_USER, password=settings.CLICKHOUSE_PASSWORD,
            database="default",
        ).command("SELECT 1")
    except Exception as exc:  # noqa: BLE001 — any failure means "not reachable"
        pytest.exit(
            f"ClickHouse not reachable at {settings.CLICKHOUSE_HOST}:{settings.CLICKHOUSE_PORT} "
            f"({exc.__class__.__name__}). Run `make up`, or set TOKENOMICS_TESTS_NO_CLICKHOUSE=1 "
            "to run only the tests that do not need it.",
            returncode=2,
        )
```

Check that `pytest.exit` with `returncode=2` is acceptable to `make test`
(it is — the target just runs pytest). Keep the existing skip in
`test_analytics_clickhouse.py` untouched: with the opt-out set it is still the
right behaviour.

**Verify**: with services up, `.venv/bin/pytest backend/tests/test_analytics_clickhouse.py -q -rs` (no env exported) → passes, `0 skipped`; with `CLICKHOUSE_PORT=1` exported → exits 2 with the message; with `TOKENOMICS_TESTS_NO_CLICKHOUSE=1 CLICKHOUSE_PORT=1` → the ClickHouse-marked tests skip as before.

### Step 6: Full gate

Run `make check`.

**Verify**: exit 0; CI YAML validator `ok`.

## Test plan

- No new test files; the conftest fixture is itself the test of the probe. Verify the three behaviours in Step 5 by hand and paste the three one-line outcomes into the PR.
- `make test` must report the same number of `passed` as before this plan (plus zero new skips).

## Done criteria

- [ ] `.github/workflows/ci.yml` test step includes the twelve `--cov=` packages and a per-package ratchet step
- [ ] `.github/dependabot.yml` has an npm ecosystem for `/web` with four groups
- [ ] `pyproject.toml` `requires-python` and ruff `target-version` agree with each other and with CI/Docker (3.14, or 3.13 with the count noted)
- [ ] `make venv` refuses an old interpreter with a sentence
- [ ] A bare `pytest backend/tests/test_analytics_clickhouse.py` with services up runs with `0 skipped`
- [ ] `make check` exits 0
- [ ] No files outside the in-scope list modified (`git status`)
- [ ] `plans/README.md` status row updated

## STOP conditions

Stop and report back (do not improvise) if:

- The measured TOTAL in Step 1 is below 60 %: the gate would need to drop by more than the ratchet allows; report the per-app numbers and let the owner choose.
- Raising `target-version` makes `ruff check --fix` touch more than ~20 files (see Step 4 — fall back to `py313`, do not mass-edit).
- `pytest.exit` in a session fixture interferes with `pytest-django`'s database setup in a way that hides the message — report and propose a `conftest.py` `pytest_sessionstart` hook instead.
- Dependabot rejects `package-ecosystem: npm` for a pnpm lockfile in this org's configuration (it supports pnpm; if a validation error appears in the GitHub UI, report it).

## Maintenance notes

- The coverage ratchet dict in CI is meant to be raised as coverage improves; a PR that lowers it needs a written reason.
- The first `web/` major batches are coupled (see the dependabot comment); take `lint-tooling` first because it has no runtime effect.
- Plan 022's `.env.example` rewrite should mention `TOKENOMICS_TESTS_NO_CLICKHOUSE` under a "Tests" heading.
