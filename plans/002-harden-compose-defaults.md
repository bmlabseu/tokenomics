# Plan 002: A bare `docker compose up` fails closed instead of booting in dev mode

> **Executor instructions**: Follow this plan step by step. Run every
> verification command and confirm the expected result before moving to the
> next step. If anything in the "STOP conditions" section occurs, stop and
> report — do not improvise. When done, update the status row for this plan
> in `plans/README.md` — unless a reviewer dispatched you and told you they
> maintain the index.
>
> **Drift check (run first)**: `git diff --stat 2769e24..HEAD -- docker-compose.yml docker-compose.dev.yml Makefile .github/workflows/ci.yml README.md .env.example backend/config/settings/base.py backend/config/settings/prod.py`
> If any in-scope file changed since this plan was written, compare the
> "Current state" excerpts against the live code before proceeding; on a
> mismatch, treat it as a STOP condition.

## Status

- **Priority**: P1
- **Effort**: M
- **Risk**: MED (the CI `compose` job and `make stack` both depend on the defaults being changed)
- **Depends on**: none
- **Category**: security
- **Planned at**: commit `2769e24`, 2026-08-27

## Why this matters

`README.md:133` says Docker Compose on a VM "is a supported deployment, not a
fallback". `docker-compose.yml` as shipped boots that deployment with
`DJANGO_SETTINGS_MODULE=config.settings.dev`, `DEBUG=True`, a Django
`SECRET_KEY` whose value is committed to the repository, published Postgres and
ClickHouse passwords, `ALLOWED_HOSTS=["*"]`, non-`Secure` cookies, and the API
(8000) and SPA (8080) published on every interface. A self-hoster who follows
the README gets full tracebacks with settings disclosure on any 500 and a
signing key anyone can read from GitHub — every session cookie, invitation
token and email-verification token is forgeable.

The dev experience must survive: `make stack` (laptop) and the CI `compose`
job (a fresh clone with no `.env`) both rely on today's defaults. The fix is
to move the permissive values into the dev overlay that `make stack` already
applies, and have CI opt in explicitly, so the base file — the one a stranger
runs — refuses to start without real secrets.

## Current state

- `docker-compose.yml` — base compose file; the insecure defaults.
- `docker-compose.dev.yml` — laptop overlay applied by every Makefile target.
- `Makefile:14-30,56-60` — `COMPOSE` variable and `stack` target.
- `.github/workflows/ci.yml:367-420` — the `compose` job (runs `docker compose up -d --build` with no `.env`).
- `backend/config/settings/dev.py`, `prod.py` — the two settings modules.
- `README.md:82-97` — Quick start; `.env.example:1-18` — the env template.

`docker-compose.yml:12-28`:

```yaml
# Defaults chosen so the quickstart works, not so it is production-ready. ...
x-app-env: &app-env
  DJANGO_SETTINGS_MODULE: ${DJANGO_SETTINGS_MODULE:-config.settings.dev}
  DJANGO_SECRET_KEY: ${DJANGO_SECRET_KEY:-<committed literal — a signing key>}
  DEBUG: ${DEBUG:-True}
  DATABASE_URL: ${DATABASE_URL:-postgres://tokenomics:tokenomics@postgres:5432/tokenomics}
  REDIS_URL: ${REDIS_URL:-redis://redis:6379/0}
  CLICKHOUSE_HOST: ${CLICKHOUSE_HOST:-clickhouse}
  ...
  CLICKHOUSE_PASSWORD: ${CLICKHOUSE_PASSWORD:-tokenomics}
  ...
  ALLOWED_HOSTS: ${ALLOWED_HOSTS:-localhost,127.0.0.1}
```

(The literal at line 17 is a credential; it is deliberately not reproduced
here.) `docker-compose.yml:43-44` — `POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:-tokenomics}`;
`:119-120` — `web` `ports: - "8000:8000"`; `:140-141` — `frontend`
`ports: - "8080:8080"`. Datastores, by contrast, bind loopback:
`:48-49` — `- "127.0.0.1:5432:5432"`.

`docker-compose.dev.yml:1-4`:

```yaml
# Laptop-sized overlay. Applied by every Makefile target; not applied by a bare
# `docker compose up`, so a VM deployment from this repo is unaffected.
#   docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d
```

Its `web` service (`:52-61`) overrides only `mem_limit`, `cpus` and `command`;
`frontend` (`:80-82`) only `mem_limit`/`cpus`. Neither sets `environment` or
`ports`.

`Makefile:17-19`:

```make
COMPOSE := env -u DATABASE_URL -u REDIS_URL -u CLICKHOUSE_HOST -u CLICKHOUSE_USER \
	-u CLICKHOUSE_PASSWORD -u DJANGO_SECRET_KEY \
	docker compose -f docker-compose.yml -f docker-compose.dev.yml
```

`backend/config/settings/dev.py:6-7,20-21`:

```python
DEBUG = True
ALLOWED_HOSTS = ["*"]
...
SESSION_COOKIE_SECURE = False
CSRF_COOKIE_SECURE = False
```

`backend/config/settings/prod.py:9-21` sets `DEBUG = False`,
`SECURE_SSL_REDIRECT = True`, HSTS, `SESSION_COOKIE_SECURE = True`,
`CSRF_COOKIE_SECURE = True`. Note `SECURE_SSL_REDIRECT`: with prod settings
and no TLS terminator, plain-HTTP health checks get a 301. The Dockerfile's
own HEALTHCHECK already sends `X-Forwarded-Proto: https` for this reason
(`Dockerfile:63-66`), and CI's compose job does not — see Step 4.

CI `compose` job, `.github/workflows/ci.yml:373-376,383-390`:

```yaml
      # No .env: a fresh clone has none, and compose must not need one.
      - name: Up
        run: |
          docker compose up -d --build
          timeout 240 sh -c 'until curl -fsS http://localhost:8000/api/v1/health >/dev/null 2>&1; do sleep 3; done'
      ...
          curl -fsS http://localhost:8000/api/v1/health/ready | tee /dev/stderr | grep -q '"status": "ok"'
          curl -fsS -o /dev/null http://localhost:8080/
```

`backend/config/settings/base.py` has no `DATA_UPLOAD_MAX_MEMORY_SIZE`
(grep returns nothing) — Django's default is 2.5 MB but only applies to form
parsing, not raw body reads; the OTLP receiver's own 4 MB cap lives in
`backend/otlp/views.py:36`. nginx caps `/api/` and `/v1/` at 32 MB
(`web/nginx.conf:34,53`) — but only when traffic goes through nginx, which
publishing 8000 lets a caller skip.

Conventions: compose comments explain the deployment reasoning; keep the
existing prose style. `.env.example` claims exhaustiveness (`:1-2`).

## Commands you will need

| Purpose | Command | Expected on success |
|---|---|---|
| Config check (base only) | `docker compose -f docker-compose.yml config` | after Step 1: exits non-zero with the `:?` message when secrets are unset; exits 0 when `DJANGO_SECRET_KEY`, `POSTGRES_PASSWORD`, `CLICKHOUSE_PASSWORD` are exported |
| Config check (dev) | `docker compose -f docker-compose.yml -f docker-compose.dev.yml config` | exits 0 with no env exported |
| Laptop stack | `make stack` then `curl -fsS http://localhost:8000/api/v1/health` | `{"status": "ok"...}` |
| CI parity | the exact commands from `.github/workflows/ci.yml` `compose` job | pass locally |
| Tests | `make test` | all pass (settings tests only) |
| Lint | `make lint` | `All checks passed!` |
| Teardown | `make stack-down`; `make nuke` if volumes must be recreated after a password change | — |

## Scope

**In scope**:
- `docker-compose.yml`
- `docker-compose.dev.yml`
- `.github/workflows/ci.yml` (the `compose` job only)
- `README.md` (Quick start / deployment notes)
- `.env.example`
- `backend/config/settings/base.py` (one added setting: `DATA_UPLOAD_MAX_MEMORY_SIZE`)

**Out of scope** (do NOT touch):
- `Makefile` — `COMPOSE` already applies the dev overlay; if you find you need
  to change it, STOP.
- `backend/config/settings/dev.py` / `prod.py` — the values are right for
  their environments; the bug is which one the base compose picks.
- `web/nginx.conf`, `Dockerfile` — separate plans (004).
- Redis `requirepass`/TLS — recorded as follow-up in Maintenance notes, not done here.

## Git workflow

- Branch: `advisor/002-harden-compose-defaults`
- Commits per step; subjects `fix(compose): ...`, `ci: ...`, `docs: ...`
- No attribution trailers. Do NOT push unless instructed.

## Steps

### Step 1: Make the base compose file fail closed

In `docker-compose.yml` `x-app-env`:

- `DJANGO_SETTINGS_MODULE: ${DJANGO_SETTINGS_MODULE:-config.settings.prod}`
- `DJANGO_SECRET_KEY: ${DJANGO_SECRET_KEY:?set DJANGO_SECRET_KEY (python -c 'import secrets; print(secrets.token_urlsafe(50))') or run 'make stack' for the laptop overlay}`
- `DEBUG: ${DEBUG:-False}`
- `CLICKHOUSE_PASSWORD: ${CLICKHOUSE_PASSWORD:?set CLICKHOUSE_PASSWORD or run 'make stack'}`
- `DATABASE_URL: ${DATABASE_URL:-postgres://tokenomics:${POSTGRES_PASSWORD:?set POSTGRES_PASSWORD or run 'make stack'}@postgres:5432/tokenomics}`

In `services.postgres.environment`: `POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:?set POSTGRES_PASSWORD or run 'make stack'}`.
In `services.clickhouse` find the `CLICKHOUSE_PASSWORD` default (around line
77) and apply the same `:?` form.

Bind the two published app ports to loopback in the base file:
`web` → `- "127.0.0.1:8000:8000"`, `frontend` → `- "127.0.0.1:8080:8080"`.
Rewrite the header comment at `:12-14`: the base file is the supported VM
deployment and refuses to start without real secrets; the laptop overlay
supplies quickstart values; TLS is terminated in front of `frontend`.

**Verify**:
`docker compose -f docker-compose.yml config >/dev/null; echo exit=$?` →
non-zero, and the error names `DJANGO_SECRET_KEY`.
`DJANGO_SECRET_KEY=x POSTGRES_PASSWORD=x CLICKHOUSE_PASSWORD=x docker compose -f docker-compose.yml config | grep -E "DJANGO_SETTINGS_MODULE|127.0.0.1:8000|127.0.0.1:8080"` →
`config.settings.prod` and both loopback bindings appear.

### Step 2: Move the quickstart values into the dev overlay

In `docker-compose.dev.yml` add a top-level `x-dev-env` anchor and attach it
to every app service (`migrate`, `web`, `otlp-writer`, `otlp-writer-metrics`,
`worker`, `beat`) via `environment:` (compose merges maps, so the overlay's
keys win):

```yaml
x-dev-env: &dev-env
  DJANGO_SETTINGS_MODULE: config.settings.dev
  DJANGO_SECRET_KEY: dev-only-not-secret
  DEBUG: "True"
  DATABASE_URL: postgres://tokenomics:tokenomics@postgres:5432/tokenomics
  CLICKHOUSE_PASSWORD: tokenomics
  POSTGRES_PASSWORD: tokenomics
```

Add `environment: {POSTGRES_PASSWORD: tokenomics}` to `postgres`, the ClickHouse
password to `clickhouse`, and re-publish the ports on all interfaces for the
laptop (`web: ports: ["8000:8000"]`, `frontend: ports: ["8080:8080"]`) — note
compose *replaces* list-valued `ports` when the overlay specifies them, so the
override is total; add `!override` only if your compose version merges lists
(check with the config command). Extend the overlay's header comment: this is
also where the quickstart's insecure defaults live, on purpose.

**Verify**:
`docker compose -f docker-compose.yml -f docker-compose.dev.yml config | grep -E "settings.dev|\"8000:8000\"|0.0.0.0:8000|8000:8000"` → shows `config.settings.dev` and an all-interfaces 8000 binding, with no `:?` error and no env exported.
`make stack` → stack comes up; `curl -fsS http://localhost:8000/api/v1/health` → `{"status": "ok"`; `make stack-down`.

### Step 3: Cap raw request bodies at the framework layer

In `backend/config/settings/base.py`, next to the OTLP settings block
(around `:289-291`), add
`DATA_UPLOAD_MAX_MEMORY_SIZE = env.int("DATA_UPLOAD_MAX_MEMORY_SIZE", default=8 * 1024 * 1024)`
with a comment: Django only enforces this on form parsing, but it is the one
framework-level ceiling that exists; the OTLP receiver has its own 4 MB cap
and nginx caps proxied bodies at 32 MB, so a bare-Django deployment still has
a documented bound.

**Verify**: `make test` → all pass; `grep -n DATA_UPLOAD_MAX_MEMORY_SIZE backend/config/settings/base.py` → one line.

### Step 4: Keep the CI compose job green, explicitly

In `.github/workflows/ci.yml` `compose` job, the `Up` step must now supply
the secrets it previously inherited. Two acceptable shapes — pick the first
unless it fails:

1. Use the dev overlay, which is what a laptop runs:
   `docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build`,
   and update the job comment: "No .env: a fresh clone has none. The overlay
   is what `make stack` applies; the base file alone must refuse to start,
   which the next step asserts."
2. Export throwaway values (`DJANGO_SECRET_KEY`, `POSTGRES_PASSWORD`,
   `CLICKHOUSE_PASSWORD`) in the job `env:` and keep the base file. If you
   choose this, the health probes hit prod settings and `SECURE_SSL_REDIRECT`
   will 301 them; add `-H 'X-Forwarded-Proto: https'` to every `curl` in the
   job (the Dockerfile healthcheck already does this for the same reason).

Add one new step before `Up`, in either shape:

```yaml
      - name: The base compose file refuses to start without real secrets
        run: |
          if docker compose -f docker-compose.yml config >/dev/null 2>err.txt; then
            echo "::error::docker-compose.yml started without DJANGO_SECRET_KEY; the fail-closed default is gone."; exit 1
          fi
          grep -q DJANGO_SECRET_KEY err.txt
```

Check the rest of the job: with shape 1 nothing else changes. The
`agent-containers` and `docker` jobs do not use compose defaults (confirm with
`grep -n "docker compose" .github/workflows/ci.yml`).

**Verify**: `python3 -c "import yaml; yaml.safe_load(open('.github/workflows/ci.yml'))"` → no error. Run the job's commands locally in order (from the `Up` step through `OTLP is reachable through the edge`) → every check passes; then `docker compose -f docker-compose.yml -f docker-compose.dev.yml down -v`.

### Step 5: Documentation and the env template

- `README.md` Quick start (`:82-97`): state that `make stack` uses the laptop
  overlay with throwaway secrets, and add a short "Deploying on a VM"
  paragraph: `docker compose up -d` refuses to start until
  `DJANGO_SECRET_KEY`, `POSTGRES_PASSWORD` and `CLICKHOUSE_PASSWORD` are set
  (in `.env` or the environment), runs prod settings, binds the app to
  loopback, and expects a TLS terminator in front of port 8080.
- `.env.example`: change `DJANGO_SETTINGS_MODULE` to `config.settings.prod`
  and `DEBUG=False`, add `POSTGRES_PASSWORD=` with a comment, and add a
  comment block at the top: the laptop path (`make stack`) needs none of
  this; a VM needs every value below set to something real.
- Add a "Rotate" note in README's deployment paragraph: any deployment that
  ever ran with the previously committed default `SECRET_KEY` must set a new
  one (which invalidates existing sessions and pending invitation links) and
  change the datastore passwords.

**Verify**: `grep -n "settings.prod" .env.example README.md` → at least one hit in each.

### Step 6: Full gate

**Verify**: `make lint` → `All checks passed!`; `make test` → all pass.

## Test plan

- No Python tests change behaviour except the added setting. The verification
  is the compose config checks in Steps 1–2 and the CI step added in Step 4,
  which is the regression test for this plan: a future edit that restores a
  default `SECRET_KEY` turns that step red.
- Manual: `make stack` + health curl (Step 2); the CI job commands run
  locally (Step 4).

## Done criteria

- [ ] `docker compose -f docker-compose.yml config` exits non-zero with no env, naming `DJANGO_SECRET_KEY`
- [ ] `docker compose -f docker-compose.yml -f docker-compose.dev.yml config` exits 0 with no env
- [ ] `grep -n '"8000:8000"\|"8080:8080"' docker-compose.yml` returns no match; both appear in `docker-compose.dev.yml`
- [ ] `grep -c "settings.dev" docker-compose.yml` → 0
- [ ] `make stack` boots and `/api/v1/health` answers; `make stack-down` cleans up
- [ ] CI `compose` job commands pass locally in order
- [ ] `make lint` and `make test` exit 0
- [ ] `git status` shows only in-scope files
- [ ] `plans/README.md` status row updated

## STOP conditions

- `docker compose` (v2) on the executor's machine does not support the
  `${VAR:?message}` form (it should; verify with the Step 1 command). Do not
  fall back to a shell wrapper.
- The dev overlay's `ports` do not replace the base binding (config still
  shows `127.0.0.1:8000`) and you would need to edit the `Makefile` to fix it.
- The CI job cannot be made green without editing a job other than `compose`.
- `make stack` fails after Step 2 for a reason unrelated to env/ports (e.g. a
  ClickHouse password mismatch on an existing volume — run `make nuke` once;
  if it persists, STOP).

## Maintenance notes

- Follow-ups deliberately left out: Redis `requirepass`/TLS (the ingest
  buffer and plaintext cache live there — see plan 003), a production
  ClickHouse users profile, and moving `CSRF_TRUSTED_ORIGINS` to a documented
  variable for the VM path.
- Reviewer: confirm no secret value (including the old default) appears in
  any committed file after this change; `git grep -n "not-secret"` should hit
  only `docker-compose.dev.yml` and the Makefile.
- If a Helm chart or ECS task definition is added later, it must reproduce
  the `:?` contract — an orchestrator will happily template an empty string.
