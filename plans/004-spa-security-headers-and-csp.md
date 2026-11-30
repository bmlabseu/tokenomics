# Plan 004: Every SPA response carries the security headers, plus a Content-Security-Policy

> **Executor instructions**: Follow this plan step by step. Run every
> verification command and confirm the expected result before moving to the
> next step. If anything in the "STOP conditions" section occurs, stop and
> report — do not improvise. When done, update the status row for this plan
> in `plans/README.md` — unless a reviewer dispatched you and told you they
> maintain the index.
>
> **Drift check (run first)**: `git diff --stat 2769e24..HEAD -- web/nginx.conf web/index.html .github/workflows/ci.yml`
> If any in-scope file changed since this plan was written, compare the
> "Current state" excerpts against the live code before proceeding; on a
> mismatch, treat it as a STOP condition.

## Status

- **Priority**: P2
- **Effort**: S
- **Risk**: LOW (a CSP that is too strict breaks the bundle visibly; the CI step catches it)
- **Depends on**: none (plan 002 changes which port CI hits; this plan's CI step uses 8080 either way)
- **Category**: security
- **Planned at**: commit `2769e24`, 2026-08-27

## Why this matters

`web/nginx.conf` sets `X-Content-Type-Options`, `X-Frame-Options` and
`Referrer-Policy` at `server` level. nginx's `add_header` is not additive
across levels: a `location` block that declares any `add_header` of its own
inherits none from the server. `location /` (the SPA document) and
`location /assets/` (every hashed JS/CSS file) both declare
`add_header Cache-Control`, so the two responses that actually reach a
browser as HTML and script are served without clickjacking, sniffing and
referrer protection. Django's `X_FRAME_OPTIONS = "DENY"` covers only
Django-rendered pages. There is no `Content-Security-Policy` anywhere, and the
dashboard renders repository names, branch names and PR titles that originate
in customer VCS webhooks.

After this plan every response from nginx carries the three headers and a
CSP tight enough to stop an injected script, and CI asserts it on `/`.

## Current state

- `web/nginx.conf` — rendered by nginx's envsubst at container start (`web/Dockerfile:25`).
- `web/index.html` — the SPA document; has one inline `<script>` (theme flash guard).
- `web/vite.config.ts` — build config; Tailwind via `@tailwindcss/vite`, echarts chunk, sourcemaps on.
- `.github/workflows/ci.yml:388-390` — the compose job's SPA curl checks.
- `backend/tests/test_smoke_deploy.py` — Django-side deploy smoke; not the right home for an nginx header check (it never runs nginx).

`web/nginx.conf:19-24,78-88`:

```nginx
    # Content-hashed assets are immutable by construction.
    location /assets/ {
        expires 1y;
        add_header Cache-Control "public, immutable";
        try_files $uri =404;
    }
    ...
    location / {
        try_files $uri $uri/ /index.html;
        add_header Cache-Control "no-cache";
    }

    add_header X-Content-Type-Options nosniff always;
    add_header X-Frame-Options DENY always;
    add_header Referrer-Policy strict-origin-when-cross-origin always;
}
```

Also `location = /healthz` (`:13-17`) declares `add_header Content-Type`, so
it loses them too (harmless, but treat uniformly).

`web/index.html:9-18` — an inline script that reads `localStorage` and sets
`data-theme` before first paint. A CSP with `script-src 'self'` blocks it
unless it carries a hash or nonce; nginx cannot mint a nonce for a static
file, so use a **hash** (`'sha256-…'`) computed from the exact script text
(Step 2), or move the script to a file under `/src/` and reference it — the
file approach is simpler and survives edits (pick it; see Step 2).

Runtime needs to verify before writing the CSP (Step 1): Tailwind v4 emits
a static stylesheet (no runtime style injection), echarts renders to
`<canvas>` (canvas is not governed by `img-src`), Vue's runtime does not use
`eval` in production builds, fonts are vendored (`Makefile` `web-fonts`
target; check `web/src` for `@font-face` `url(` references — they must be
same-origin), `favicon.svg` is same-origin, and the API is same-origin via
the nginx proxy so `connect-src 'self'` suffices.

CI check to extend, `.github/workflows/ci.yml:388-390`:

```yaml
      - name: The SPA is served and proxies to the API
        run: |
          curl -fsS -o /dev/null http://localhost:8080/
          curl -fsS http://localhost:8080/api/v1/health | grep -q '"status": "ok"'
```

## Commands you will need

| Purpose | Command | Expected on success |
|---|---|---|
| Build SPA image | `docker build -t tokenomics-frontend-test web` | exit 0 |
| Run it standalone | `docker run --rm -d -p 18080:8080 -e API_UPSTREAM=http://127.0.0.1:1 --name tokenomics-fe tokenomics-frontend-test` | container id |
| Header check | `curl -sI http://localhost:18080/ \| grep -Ei "x-frame-options\|x-content-type\|referrer-policy\|content-security-policy"` | four lines |
| Asset header check | `f=$(curl -s http://localhost:18080/ \| grep -o '/assets/[^"]*\.js' \| head -1); curl -sI "http://localhost:18080$f" \| grep -Ei "x-frame-options\|content-security-policy"` | two lines |
| Stop | `docker rm -f tokenomics-fe` | — |
| Web checks | `make web-check` | pass |
| nginx syntax (optional) | `docker run --rm -v $PWD/web/nginx.conf:/etc/nginx/templates/default.conf.template -e NGINX_PORT=8080 -e API_UPSTREAM=http://x nginx:1.27-alpine nginx -t` | `syntax is ok` |

## Scope

**In scope**:
- `web/nginx.conf`
- `web/index.html` (move the inline theme script to a file)
- a new file `web/public/theme-init.js` (or `web/src/theme-init.ts` if Vite must process it — prefer `public/` so it is served verbatim and cacheable)
- `.github/workflows/ci.yml` (the compose job's SPA check only)

**Out of scope**:
- `backend/config/settings/prod.py` security settings — already correct for Django-rendered pages.
- `web/Dockerfile` — no change needed.
- Any Vue component — if a component needs an inline style/script exception, STOP and report rather than loosening the CSP.

## Git workflow

- Branch: `advisor/004-spa-security-headers-and-csp`
- Commits: `fix(web): serve security headers from every nginx location`, `feat(web): add a content security policy`, `ci: assert the SPA security headers`
- No attribution trailers. Do NOT push unless instructed.

## Steps

### Step 1: Inventory what the bundle needs (read-only)

Build once and inspect: `cd web && pnpm build` (writes `web/dist`, which is
git-ignored — confirm with `git check-ignore web/dist`). Then:

- `grep -o "url([^)]*)" dist/assets/*.css | sort -u` → only relative/same-origin URLs (fonts, svg). Any `https://` hit → note it; it needs a `font-src`/`img-src` entry.
- `grep -l "new Function\|eval(" dist/assets/*.js` → expected: no matches (if echarts or Vue matched, note it; do NOT add `'unsafe-eval'` without a STOP report).
- `grep -c "<style" dist/index.html` and look for `style="` attributes injected at runtime by components: `grep -rn 'style="' web/src --include=*.vue | wc -l`. Vue `:style` bindings set inline styles via the DOM API, which CSP `style-src` **does not** block (only `<style>` elements and `style` attributes in parsed HTML). echarts sets inline styles on its container the same way. So `style-src 'self'` should hold; if the build injects a `<style>` tag (Vite dev does, production does not), note it.

**Verify**: record the three results in the commit message body of Step 3.

### Step 2: Make the headers uniform

In `web/nginx.conf`, remove the three server-level `add_header` lines
(`:85-87`) and replace them with an `include`-free, explicit repetition inside
**every** `location` that declares an `add_header` (`/healthz`, `/assets/`,
`/`) **and** at server level for the proxied locations that declare none.
Simplest correct form: define the three lines once at server level *and*
repeat them verbatim in `/healthz`, `/assets/` and `/`, each with `always`.
Add a comment above the server-level block explaining nginx's non-additive
`add_header` inheritance — a future `add_header` in a proxied location will
silently drop them again, which is why the CI step in Step 4 exists.

Move the inline theme script: create `web/public/theme-init.js` with the
exact body of the script at `web/index.html:12-17` (the `try { … } catch {}`
block), and change `index.html` to `<script src="/theme-init.js"></script>`
in the same position (before the app script, in `<head>`). Keep the comment
explaining why it runs before first paint.

**Verify**: `cd web && pnpm build` → exit 0; `grep -c "<script>" web/index.html` → 0; `ls web/dist/theme-init.js` → exists (Vite copies `public/` verbatim).

### Step 3: Add the CSP

Add to the same three locations (and server level) one more `add_header`:

```nginx
add_header Content-Security-Policy "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'" always;
```

Adjust only from Step 1's inventory: add an origin to `font-src`/`img-src` if
a same-origin-only rule provably breaks (record why in a comment). Do not add
`'unsafe-inline'` to `script-src` or `'unsafe-eval'` at all. `frame-ancestors
'none'` duplicates `X-Frame-Options DENY` deliberately — old browsers read one,
new ones the other.

Rebuild the image and run the header checks from the commands table. Then
open the running container's SPA in a browser (`http://localhost:18080/`,
API calls will fail because there is no upstream — that is fine) and check
the console for CSP violations: expected none for the login page rendering,
theme init, fonts and the favicon.

**Verify**: header check → four header lines on `/`; asset check → CSP and
X-Frame-Options present on a hashed asset; browser console shows no
`Content-Security-Policy` violation on load.

### Step 4: Assert it in CI

In `.github/workflows/ci.yml`, extend the compose job's "The SPA is served
and proxies to the API" step:

```yaml
          headers=$(curl -sI http://localhost:8080/)
          for h in "x-frame-options: DENY" "x-content-type-options: nosniff" "referrer-policy:" "content-security-policy:"; do
            echo "$headers" | grep -qi "$h" || { echo "::error::missing header on /: $h"; exit 1; }
          done
          asset=$(curl -s http://localhost:8080/ | grep -o '/assets/[^"]*\.js' | head -1)
          curl -sI "http://localhost:8080$asset" | grep -qi "content-security-policy:" || { echo "::error::CSP missing on $asset"; exit 1; }
```

If plan 002 has landed and the compose job hits the API through
`X-Forwarded-Proto`, this step is unaffected — it reads the SPA on 8080.

**Verify**: `python3 -c "import yaml; yaml.safe_load(open('.github/workflows/ci.yml'))"` → ok; run the added shell against the standalone container on port 18080 (substitute the port) → passes.

### Step 5: Gate

**Verify**: `make web-check` → pass; `docker rm -f tokenomics-fe`.

## Test plan

- No unit tests: nginx behaviour is only observable with nginx running. The
  regression test is the CI step in Step 4 (compose job), plus the manual
  standalone-container check in Step 3.
- `make web-check` covers the moved theme script (vue-tsc/vite build) — add a
  vitest only if `web/src/test/setup.ts` already exercises `index.html`
  (it does not today; skip).

## Done criteria

- [ ] `grep -c "X-Frame-Options" web/nginx.conf` ≥ 4 (server + three locations)
- [ ] `grep -c "Content-Security-Policy" web/nginx.conf` ≥ 4
- [ ] `grep -c "unsafe-eval\|unsafe-inline" web/nginx.conf` → 0 (unless Step 1 documented a necessity in a comment; then exactly the documented exception)
- [ ] `grep -c "<script>" web/index.html` → 0
- [ ] Standalone container: `/` and one `/assets/*.js` both return the four headers
- [ ] CI yaml parses; the added check passes locally
- [ ] `make web-check` exits 0
- [ ] `git status` shows only in-scope files
- [ ] `plans/README.md` status row updated

## STOP conditions

- Step 1 finds `eval`/`new Function` in the production bundle, or a
  third-party origin in CSS `url()` — report the exact file; do not loosen the
  policy on your own.
- The browser console shows a CSP violation from a Vue component after
  Step 3 (e.g. an `<iframe>` or inline `<style>` a component injects) —
  report the component; do not add `'unsafe-inline'`.
- `web/nginx.conf` no longer matches the excerpt.

## Maintenance notes

- Any new `location` in `nginx.conf` that declares `add_header` must repeat
  the security headers; the CI step catches `/` and one asset, not every
  location. Consider an `include security-headers.conf;` snippet if a fourth
  location appears.
- If a future feature loads a third-party script (analytics, a payment
  widget), it needs a `script-src` entry and a review, not `'unsafe-inline'`.
- `report-uri`/`report-to` was not added: there is nowhere to send reports
  yet (see the observability plan in this series).
