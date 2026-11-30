# Connecting a code host

Tokenomics's headline claim is "what did that pull request cost". A pull request
reaches the product only through a `vcs.Installation` row: every webhook
receiver looks one up and drops the delivery when none matches, and every
collection task needs one to authenticate against the provider. This page is
what an operator sets up once, per environment, so "Connect GitHub / GitLab /
Bitbucket" in Settings actually works.

Every URL below is derived from `PUBLIC_BASE_URL` — the public HTTPS origin of
your edge (nginx in the bundled `docker-compose.yml`), never from a request's
`Host` header, which a reverse proxy can rewrite. `GET
.../settings/installations/providers` (admin-only, in-product) shows the exact
URLs for your deployment with a copy button, so treat the values below as the
shape rather than something to paste verbatim.

## GitHub

One GitHub App for the whole deployment — not one per customer organisation.
Everyone who connects GitHub installs the same App on their own GitHub
org or account; the private key is app-global and lives in this server's
environment, never in a per-installation database row.

1. **Create the App**: GitHub → Settings → Developer settings → GitHub Apps →
   New GitHub App.
   - **Homepage URL**: your `PUBLIC_BASE_URL`.
   - **Callback URL**: `{PUBLIC_BASE_URL}/api/v1/vcs/github/callback`. Leave
     "Request user authorization (OAuth) during installation" **unchecked** —
     the callback authenticates the admin via their existing Tokenomics session,
     not a separate GitHub OAuth grant.
   - **Setup URL**: also `{PUBLIC_BASE_URL}/api/v1/vcs/github/callback` (or
     leave it unset; GitHub redirects to the callback URL either way after
     install).
   - **Webhook URL**: `{PUBLIC_BASE_URL}/api/v1/webhooks/github`.
   - **Webhook secret**: generate one (`python -c "import secrets;
     print(secrets.token_urlsafe(32))"`) and set it both here and as
     `GITHUB_WEBHOOK_SECRET` below. Unlike GitLab and Bitbucket, which each
     get a secret generated per connection, a GitHub App has exactly one
     webhook secret for every installation of it.
   - **Repository permissions**: `Pull requests` — Read-only, `Metadata` —
     Read-only (mandatory). Nothing else.
   - **Subscribe to events**: `Pull request`, `Pull request review`. These
     match `vcs.webhooks.github.HANDLED_EVENTS` exactly — subscribing to
     fewer silently starves the receiver, and subscribing to more just sends
     events it acknowledges and discards.
   - **Where can this GitHub App be installed?**: Any account, unless every
     customer installing it belongs to one GitHub organisation you control.
2. **Generate a private key** on the App's settings page and download the
   `.pem`. Base64-encode it onto one line (`base64 -w0 private-key.pem`) and
   set it as `GITHUB_APP_PRIVATE_KEY_B64` — the form that survives a `.env`
   file or a compose `environment:` block intact, since neither preserves a
   PEM's real newlines. (`GITHUB_APP_PRIVATE_KEY` accepts the raw PEM instead,
   for an operator who mounts it from a Docker secret or file; set exactly
   one of the two, never both — the server refuses to start otherwise.)
3. **Note the App ID and slug** from the same page.
4. **Set the environment** (`.env` or your orchestrator's secret store):

   ```
   GITHUB_APP_ID=123456
   GITHUB_APP_SLUG=your-app-slug
   GITHUB_APP_PRIVATE_KEY_B64=<base64 of the .pem>
   GITHUB_WEBHOOK_SECRET=<the secret from step 1>
   ```

5. Restart the API and worker processes so the new settings take effect.
6. In Tokenomics, an owner or admin opens **Settings → Code hosts → Connect
   GitHub**. This opens GitHub's own "Install App" screen in a new tab;
   installing it redirects back to the callback above, which creates the
   `Installation` row and queues repository discovery. Repositories and their
   pull requests appear within one discovery run.

## GitLab

An OAuth application, since GitLab has no GitHub-App analogue. Works against
gitlab.com by default; the connect flow accepts a self-managed instance's URL
too.

1. **Create the application**: GitLab → your user or group → Settings →
   Applications (self-managed: Admin Area → Applications, for an
   instance-wide app every organisation can use).
   - **Redirect URI**: `{PUBLIC_BASE_URL}/api/v1/vcs/gitlab/callback`.
   - **Scopes**: `api`. Not `read_api` — repository discovery registers a
     webhook on every project it finds
     (`POST /projects/{id}/hooks`), and GitLab's hooks endpoint requires
     write access; a read-only scope lets every read succeed while every
     webhook registration fails silently in the background.
   - **Confidential**: yes.
2. **Note the Application ID and secret**.
3. **Set the environment**:

   ```
   GITLAB_OAUTH_CLIENT_ID=<application id>
   GITLAB_OAUTH_CLIENT_SECRET=<secret>
   ```

4. Restart the API and worker processes.
5. In Tokenomics, an owner or admin opens **Settings → Code hosts → Connect
   GitLab**. For a self-managed instance, the connect flow takes an optional
   base URL before redirecting to your instance's own authorise screen;
   gitlab.com is the default. Authorising redirects back to the callback
   above, which creates the `Installation` row (scoped to the token's own
   projects — `membership=true` at Developer access or above) and queues
   discovery. Each discovered project gets a webhook registered for
   `merge_requests_events`, pointed at
   `{PUBLIC_BASE_URL}/api/v1/webhooks/gitlab`
   (`vcs.webhooks.gitlab.HANDLED_EVENTS` is exactly `Merge Request Hook`).

Access and refresh tokens are stored encrypted and refreshed automatically
five minutes before they expire; there is nothing to rotate by hand.

## Bitbucket

Bitbucket Cloud has no install flow that fits the other two, so the connect
form *is* the flow — nothing to register on Bitbucket's side beforehand.

1. **Create an app password**: Bitbucket → Personal settings → App passwords
   → Create app password.
   - **Permissions**: `Repositories: Read`, `Pull requests: Read`,
     `Webhooks: Read and write`. The last is what lets `discover_repositories`
     register the per-repository webhook
     (`POST /2.0/repositories/{workspace}/{repo}/hooks`) that carries
     `pullrequest:created`, `pullrequest:updated`, `pullrequest:fulfilled`
     and `pullrequest:rejected` — matching
     `vcs.webhooks.bitbucket.HANDLED_EVENTS` exactly, and signed with a
     secret generated by Tokenomics (Bitbucket Cloud has supported a signed hook
     secret since 2023; an older workspace that rejects the `secret` field is
     a configuration this product refuses to fall back to an unsigned hook
     for — report it rather than working around it).
2. In Tokenomics, an owner or admin opens **Settings → Code hosts** and fills in
   the Bitbucket form: **workspace** (the slug in your Bitbucket URLs),
   **username**, and the **app password** from step 1. The backend probes
   `GET /2.0/workspaces/{workspace}` with these credentials before saving —
   a bad app password is refused immediately with "Bitbucket rejected these
   credentials", not discovered hours later in a `last_error` column nobody
   is watching.
3. Submitting the form creates the `Installation` row immediately (there is
   no redirect to wait on) and queues discovery.

## After connecting: what to expect

- **Discovery** (`vcs.tasks.discover_repositories`) runs once immediately
  after a connection is made, and again nightly for every installation
  (`sweep-vcs-discovery`, offset ten minutes from the repository-level
  reconciliation sweep) so a repository added to an already-connected
  installation is picked up without reconnecting anything.
- Each discovered repository gets a 90-day backfill queued
  (`collect_pull_requests`), so a newly connected org sees a populated
  dashboard rather than only pull requests opened from today onward.
- A webhook delivery for a repository the product has not discovered yet
  (the app was just installed, or a repository was just created) is kept in
  staging and logged rather than dropped; the next discovery run for that
  installation replays it automatically.
- **Rotate secret** (Settings → Code hosts, per row) is the answer to "our
  secret leaked": the old secret stops verifying the instant it is rotated,
  with no window where both work. GitHub has no per-installation secret to
  rotate here — its webhook secret is the one configured on the App itself
  in step 1 above.
- **Remove** deletes the `Installation` row but keeps its repositories and
  their pull requests; they simply stop receiving new deliveries and stop
  being collected from until reconnected.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| "GitHub App is not configured on this server" / "GitLab OAuth is not configured on this server" | The corresponding environment variables above are not set on the API process. Restart after setting them — they are read once, at process start. |
| Webhook deliveries show as failed in the provider's own UI | Compare the secret configured on the provider against the one shown in Tokenomics (GitHub: the App's own webhook secret; GitLab/Bitbucket: per-installation, shown once at connect time — rotate if it was lost). |
| Repositories never appear after connecting | Check the installation's row in Settings for a `last_error`; it is set whenever a discovery run raises, and cleared the next time one succeeds. |
| A pull request in a repository not yet discovered never appears | Confirm the installation's `last_synced_at` is set — an installation whose first discovery run failed never registers a webhook or backfills, and the nightly sweep retries it the same way. |
