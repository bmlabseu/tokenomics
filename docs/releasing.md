# Releasing

Tokenomics has not cut a release yet -- this page describes the machinery for when
it does. Read [`deployment.md`](deployment.md) first if you are the one
upgrading a running instance; this page is about producing the artifacts
that upgrade moves between.

## Versioning

`pyproject.toml`'s `[project].version` is the single source of truth. Nothing
else defines a version independently: `/api/v1/health` reads it at runtime
(`backend/common/version.py`), the release workflow reads it to validate the
tag being pushed, and the GHCR image tags and the git tag are both derived
from it.

Pre-1.0, this project follows the pre-1.0 convention of semantic versioning
rather than full SemVer -- there is no API-stability promise a `0.x` version
number could make yet:

- **PATCH** (`0.1.0` -> `0.1.1`): a fix, or a change with no migration and no
  removed capability.
- **MINOR** (`0.1.0` -> `0.2.0`): a new capability, a Postgres or ClickHouse
  migration, an environment variable becoming required, or a breaking change
  to anything -- pre-1.0, MINOR is where SemVer would put a breaking change,
  because there is no MAJOR to spend on it yet.
- **MAJOR** stays `0` until the project makes an API-stability commitment
  worth calling `1.0.0`. Moving to `1.0.0` is a deliberate announcement, not
  a version bump that happens to come after `0.9.x`.

A version bump is a normal commit on `main`, reviewed like any other change
to `pyproject.toml` -- it is not part of `make release` (see below), which
only ever *reads* the version, never sets it. This keeps "what will the next
release be called" a decision made in a PR, with the same review a schema
migration gets, rather than a side effect of running a script.

## The process

1. **Land the version bump.** A normal PR that changes
   `pyproject.toml`'s `version` and nothing else (or bundles it with the last
   change of a release cycle) merges to `main` like any other change.
2. **Prepare the release commit.**

   ```bash
   make release-check VERSION=x.y.z   # clean tree, version matches, CHANGELOG
                                       # has something to release, make check is green
   make release VERSION=x.y.z         # renames CHANGELOG's [Unreleased] section,
                                       # commits, prints the tag/push commands
   ```

   `make release` stops there. It does not run `git tag` or `git push` --
   see "Why a human pushes the tag" below.
3. **A human runs the printed commands:**

   ```bash
   git tag -a vx.y.z -m 'vx.y.z'
   git push origin main
   git push origin vx.y.z
   ```

   Pushing the tag is what starts everything else.
4. **`.github/workflows/release.yml` takes over.** It re-runs the lint, test
   and web gates from scratch (not a `workflow_call` into `ci.yml` -- see the
   workflow's own comment on why), confirms the tag matches
   `pyproject.toml`, builds and pushes multi-arch (`amd64`+`arm64`) images
   for the backend and frontend to `ghcr.io/bmlabseu/tokenomics` and
   `ghcr.io/bmlabseu/tokenomics-frontend` tagged both `vx.y.z` and `latest`,
   attaches an SBOM to each pushed manifest, and signs both images with
   `cosign` keyless. It finishes by opening a **draft** GitHub release with
   this version's `CHANGELOG.md` section as the body and
   `docker-compose.release.yml` -- the same file `make release` would
   generate locally via `scripts/make-release-compose.py`, a copy of
   `docker-compose.yml` with every `build:` block replaced by the `image:`
   just pushed -- attached as an asset.
5. **A human publishes the draft.** Reading the generated notes and the
   attached compose file before they go out is the entire reason the release
   is a draft (see below); publishing is a click, not a workflow step.

## Why a human pushes the tag

Nothing in this repository's automation holds a credential capable of moving
a tag or rewriting what `main` points at. `make release` prepares everything
a tag push needs and then stops, on purpose: the same reasoning as
CLAUDE.md's rule that a commit or PR in this repository is always
attributable to a person, applied to the release itself. A release is a
public claim ("this is what v1.2.0 is") made on the maintainers' behalf, and
it should always trace back to a specific person's decision to push that
tag, not to a script that decided a preflight was green enough to publish on
its own.

## Why the GitHub release is a draft

By the time the workflow reaches the `release` job, the images are already
built, pushed and signed -- a draft release does not gate that; it gates the
one thing worth a human's eyes before it becomes the public "Latest"
release: does the changelog say what actually shipped, and is the attached
`docker-compose.release.yml` the file an operator should actually run. A
release note that undersells or oversells a change is a worse failure mode
than a slow release, and it is much cheaper to fix in a draft than after
someone has already pinned a deployment to it.

## Upgrading

This page is about producing a release; running one against a live
deployment (upgrade order, why the writers stop first, backups) is
[`deployment.md`](deployment.md#upgrades). In short: back up
(`make backup`), stop `otlp-writer`/`otlp-writer-metrics`, run `migrate`,
restart the writers, then roll `web`, `worker`, `beat` and `frontend`.

## Rollback

There is no automated rollback command, on purpose -- a rollback is a
deployment decision with two independent parts, and conflating them into one
button hides which part actually needs undoing:

1. **The application.** Point `docker-compose.release.yml` (or your own
   deployment config) at the previous release's image tag and redeploy --
   every release's images stay in GHCR indefinitely, so the previous
   `vx.y.z` is always pullable.
2. **The data.** If a migration in the release being rolled back changed
   schema or data in a way the previous application version cannot read, the
   application rollback alone is not enough -- run the restore drill
   (`make restore-drill`, see [`operations.md`](operations.md#restoring))
   against the pre-upgrade backup `make backup` took before you migrated, and
   if it checks out, `make restore` for real. A rollback that only reverts
   the image while a since-migrated schema stays in place can be worse than
   not rolling back at all -- check the release's CHANGELOG entry for
   whether it shipped a migration before deciding whether step 2 is needed.
