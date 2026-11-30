.DEFAULT_GOAL := help
SHELL := /bin/bash
PY := ./.venv/bin/python
PYTEST := ./.venv/bin/pytest
RUFF := ./.venv/bin/ruff
MANAGE := cd backend && ../.venv/bin/python manage.py

# docker-compose.dev.yml caps memory and CPU on every service and trims
# ClickHouse down from server defaults to laptop ones. It is applied here rather
# than named docker-compose.override.yml so a bare `docker compose up` on a VM
# still gets production sizing.
#
# The `env -u` matters: the exports below point at published loopback ports for
# host processes, and compose interpolates the same names into the containers'
# environment, where localhost is the container itself. Without this the app
# services come up pointing at a Postgres that is not there.
#
# CLICKHOUSE_PASSWORD, DJANGO_SECRET_KEY and POSTGRES_PASSWORD are deliberately
# NOT unset: they are identical for host tools and containers (no
# localhost-vs-service-name split), and the base compose file now requires
# them (`${VAR:?...}`) with no default -- stripping them here would fail
# `make stack` on the exact contract Step 1 of the compose-hardening added.
COMPOSE := env -u DATABASE_URL -u REDIS_URL -u CLICKHOUSE_HOST -u CLICKHOUSE_USER \
	docker compose -f docker-compose.yml -f docker-compose.dev.yml

# Local runs talk to the compose services on published loopback ports; the
# containers themselves use service names. Same code, different env.
export DATABASE_URL ?= postgres://tokenomics:tokenomics@localhost:5432/tokenomics
export REDIS_URL ?= redis://localhost:6379/0
export CLICKHOUSE_HOST ?= localhost
# The settings default is empty, but compose starts ClickHouse with a password.
# Without this every ch_* target fails authentication on a fresh clone.
export CLICKHOUSE_USER ?= tokenomics
export CLICKHOUSE_PASSWORD ?= tokenomics
export DJANGO_SECRET_KEY ?= dev-only-not-secret
# The base compose file now refuses to guess this (see docker-compose.yml);
# `make stack`/`make up` supply the laptop default here, same as the two above.
export POSTGRES_PASSWORD ?= tokenomics

.PHONY: help
help:
	@grep -hE '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2}'

.PHONY: venv
venv: ## Create the virtualenv and install dependencies
	@python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 14) else 1)' \
		|| { echo "Tokenomics needs Python 3.14+ (found $$(python3 --version)); see pyproject.toml"; exit 1; }
	python3 -m venv .venv
	./.venv/bin/pip install -q -e ".[dev]"

.PHONY: up
up: ## Start postgres, redis and clickhouse
	# --wait blocks on these three healthchecks. Counting healthy containers
	# instead never terminates once the application services are up too.
	$(COMPOSE) up -d --wait postgres redis clickhouse

.PHONY: down
down: ## Stop all services
	$(COMPOSE) down

.PHONY: nuke
nuke: ## Stop services and delete all data volumes
	$(COMPOSE) down -v

.PHONY: stack
stack: ## Run the whole thing in docker: datastores, API, writer, worker, beat, SPA
	$(COMPOSE) up -d --build --wait
	@echo
	@echo "  API   http://localhost:8000"
	@echo "  SPA   http://localhost:8080"
	@echo
	@echo "  make claude   point your Claude Code at it"
	@echo "  make logs     follow"

.PHONY: stack-down
stack-down: ## Stop the full stack, keeping data
	$(COMPOSE) stop

.PHONY: ps
ps: ## Show service status and memory use
	@$(COMPOSE) ps
	@echo
	@docker stats --no-stream --format 'table {{.Name}}\t{{.MemUsage}}\t{{.CPUPerc}}' \
		$$($(COMPOSE) ps -q 2>/dev/null) 2>/dev/null || true

.PHONY: logs
logs: ## Follow logs from the application services
	$(COMPOSE) logs -f web otlp-writer worker beat

.PHONY: backup
backup: ## Dump Postgres and ClickHouse into the backups volume (keeps BACKUP_KEEP)
	COMPOSE_CMD="$(COMPOSE)" scripts/backup.sh

.PHONY: restore-drill
# `/backups` also holds the `clickhouse/` subdirectory ClickHouse's own
# native BACKUP writes into (see deploy/clickhouse/backups.xml), which sorts
# after every stamp -- listing it unfiltered would hand `tail -1` that
# directory name instead of the newest stamp, so this greps for the stamp
# format scripts/backup.sh actually writes.
restore-drill: ## Restore the newest backup into scratch databases and verify row counts
	COMPOSE_CMD="$(COMPOSE)" scripts/restore.sh "$$($(COMPOSE) exec -T postgres sh -c 'ls -1 /backups | grep ^[0-9] | sort | tail -1')" --drill

.PHONY: restore
restore: ## Restore a backup over the live databases: make restore STAMP=... RESTORE_I_UNDERSTAND=1
	COMPOSE_CMD="$(COMPOSE)" scripts/restore.sh "$(STAMP)"

.PHONY: ch-config-check
ch-config-check: ## Parse the ClickHouse dev and prod config before docker refuses to start on it
	@python3 -c "import sys, xml.etree.ElementTree as E; [E.parse(p) for p in sys.argv[1:]]" \
		deploy/clickhouse/dev-config.xml deploy/clickhouse/dev-users.xml deploy/clickhouse/backups.xml \
		deploy/clickhouse/prod-users.xml
	@echo "clickhouse dev and prod config parses"

.PHONY: migrate
migrate: ## Apply Postgres migrations
	$(MANAGE) migrate

.PHONY: ch-migrate
ch-migrate: ## Apply pending ClickHouse migrations
	$(MANAGE) ch_migrate

# Postgres first, ClickHouse second, and both before anything serves: the
# ClickHouse migrations are tracked in ClickHouse and know nothing about
# Django's, so "migrated" only means something if both have run.
.PHONY: dev
dev: up migrate ch-migrate ## Bring everything up and run the API
	$(MANAGE) runserver 0.0.0.0:8000

.PHONY: demo
demo: up migrate ch-migrate ## Seed a demo tenant so the dashboards have numbers
	$(MANAGE) seed_demo

.PHONY: writer
writer: ## Run the ClickHouse writer against the local streams
	$(MANAGE) otlp_writer --stream events --consumer local

.PHONY: worker
worker: ## Run a Celery worker
	cd backend && ../.venv/bin/celery -A config worker -l info

.PHONY: test
test: ## Run the test suite
	DATABASE_URL=postgres://tokenomics:tokenomics@localhost:5432/tokenomics_test \
	REDIS_URL=redis://localhost:6379/1 $(PYTEST) backend/tests -q

.PHONY: lint
lint: ## Lint and format-check
	$(RUFF) check backend agent
	$(RUFF) format --check backend agent

.PHONY: fmt
fmt: ## Auto-format
	$(RUFF) check --fix backend agent
	$(RUFF) format backend agent

.PHONY: schema
schema: ## Regenerate the OpenAPI schema the SPA's types are built from
	$(MANAGE) spectacular --file ../schema.yaml
	@echo "wrote schema.yaml — commit it; CI fails on an uncommitted diff"

.PHONY: check
check: lint test web-check ## Everything CI runs

# ---------------------------------------------------------------------------
# Releasing. See docs/releasing.md for the full process -- this only ever
# prepares a release commit; tagging and pushing stay a human's decision, so
# neither target below runs `git tag` or `git push`.
# ---------------------------------------------------------------------------

.PHONY: release-check
release-check: ## Preflight for a release: make release-check VERSION=x.y.z
	@test -n "$(VERSION)" || { echo "usage: make release-check VERSION=x.y.z"; exit 1; }
	@git diff --quiet && git diff --cached --quiet || \
		{ echo "release-check: working tree is not clean"; exit 1; }
	@pyver=$$($(PY) -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])'); \
		test "$$pyver" = "$(VERSION)" || \
		{ echo "release-check: pyproject.toml says $$pyver, expected $(VERSION) -- bump it first"; exit 1; }
	@awk '/^## \[Unreleased\]/{flag=1; next} /^## \[/{flag=0} flag && NF' CHANGELOG.md | grep -q . || \
		{ echo "release-check: CHANGELOG.md's [Unreleased] section is empty -- nothing to release"; exit 1; }
	$(MAKE) check
	@echo "release-check: $(VERSION) is ready to tag"

.PHONY: release
release: release-check ## Prepare a release commit: make release VERSION=x.y.z (never tags or pushes)
	$(PY) scripts/bump-changelog.py "$(VERSION)"
	git add CHANGELOG.md
	git commit -m "chore(release): $(VERSION)"
	@echo
	@echo "Release commit created. To publish v$(VERSION), a human runs:"
	@echo
	@echo "  git tag -a v$(VERSION) -m 'v$(VERSION)'"
	@echo "  git push origin main"
	@echo "  git push origin v$(VERSION)"
	@echo
	@echo "Pushing the tag triggers .github/workflows/release.yml."

# ---------------------------------------------------------------------------
# Dogfooding: point this machine's Claude Code at the local Tokenomics.
# ---------------------------------------------------------------------------
# The hook runs straight out of the working tree rather than being copied to
# /opt, so editing it takes effect on the next session with no reinstall.
HOOK := $(CURDIR)/agent/hooks/cc_context.py
TOKENOMICS_LOCAL_ENDPOINT ?= http://localhost:8000

# Two details worth keeping:
#   * not a pipe, because a failing local_setup would otherwise reach
#     claude-local.py as empty stdin and surface as a JSON error rather than the
#     Django traceback that actually says what went wrong;
#   * the installed token is handed back in, so re-running this does not revoke
#     the key the Claude Code you have open is still exporting with.
define mint_and_install
	@set -e; \
	umask 077; \
	payload=$$(mktemp); \
	trap 'rm -f "$$payload"' EXIT; \
	installed=$$($(PY) scripts/claude-local.py --print-token); \
	( $(MANAGE) local_setup --endpoint '$(TOKENOMICS_LOCAL_ENDPOINT)' --hook '$(HOOK)' \
		--existing-token "$$installed" $(1) ) > "$$payload"; \
	$(PY) scripts/claude-local.py < "$$payload"
endef

.PHONY: claude
claude: up migrate ch-migrate ## Configure this machine's Claude Code to report to the local Tokenomics
	$(call mint_and_install,)
	@echo
	@echo "Restart Claude Code. It will ask you to approve the telemetry endpoint"
	@echo "and the hooks once. Rejecting exits Claude Code, so accept both."
	@echo "Then: make stack (if not running) and open http://localhost:8080"

.PHONY: claude-rotate
claude-rotate: ## Issue a fresh local ingest key and reconfigure Claude Code
	$(call mint_and_install,--rotate)

.PHONY: claude-status
claude-status: ## Show what Tokenomics has configured in ~/.claude/settings.json
	@$(PY) scripts/claude-local.py --show

.PHONY: claude-off
claude-off: ## Remove Tokenomics's settings and hooks from ~/.claude/settings.json
	@$(PY) scripts/claude-local.py --remove

# ---------------------------------------------------------------------------
# web/ -- the Vue SPA. Its own pnpm workspace, so the repo root stays
# Python-only and `make venv` does not have to know about node.
# ---------------------------------------------------------------------------
# `cd web && pnpm`, not `pnpm --dir web`: pnpm reads .npmrc from the working
# directory, and --dir would silently ignore web/.npmrc.
PNPM := cd web && pnpm

.PHONY: web-install
web-install: ## Install SPA dependencies
	$(PNPM) install

.PHONY: web-dev
web-dev: ## Run the SPA on :5173, proxying /api to the API on :8000
	$(PNPM) dev

.PHONY: web-build
web-build: ## Type-check and build the SPA into web/dist
	$(PNPM) build

.PHONY: web-test
web-test: ## Run the SPA unit and component tests
	$(PNPM) test

.PHONY: web-lint
web-lint: ## Lint and format-check the SPA
	$(PNPM) lint
	$(PNPM) exec prettier --check src

.PHONY: web-fonts
web-fonts: ## Re-vendor the Geist woff2 files out of the npm package
	cp web/node_modules/geist/dist/fonts/geist-sans/Geist-Variable.woff2 web/src/assets/fonts/
	cp web/node_modules/geist/dist/fonts/geist-mono/GeistMono-Variable.woff2 web/src/assets/fonts/

.PHONY: web-check
web-check: web-lint web-test web-build ## Everything CI runs for the SPA

.PHONY: check-all
check-all: check web-check ## Backend and SPA together

# Not 7000, and not 5000: macOS ControlCenter holds both for AirPlay Receiver,
# on IPv6. `localhost` resolves to ::1 first, so a server bound to IPv4 there
# looks like it started fine and the browser gets AirPlay's 403 instead.
SITE_PORT ?= 7001

.PHONY: site
site: ## Serve the marketing site (SITE_PORT, default 7001)
	@test -f site/assets/media/demo.mp4 || $(MAKE) site-media
	cd site && python3 -m http.server $(SITE_PORT)

.PHONY: site-media
site-media: ## Re-record the marketing hero, dark, into the site's media directory
	cd scripts/demo-video && ./.venv/bin/python record.py \
		--scene tokenomics_hero --out ../../site/assets/media
