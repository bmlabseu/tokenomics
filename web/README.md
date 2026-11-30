# web — the Tokenomics SPA

Vue 3, Vite, TypeScript, Tailwind v4, Reka UI, TanStack Query, Pinia, ECharts.
Its own pnpm workspace, so the repository root stays Python-only.

```bash
make web-install   # pnpm install
make web-dev       # :5173, proxying /api and /accounts to the API on :8000
make web-build     # type-check, then build into web/dist
make web-test      # vitest
make web-check     # lint + test + build
```

The dev server proxies to `http://localhost:8000` by default; override with
`VITE_API_TARGET`. Run `make dev` in another terminal for the API, and
`make demo` once to seed a tenant with numbers in it.

---

## Two rules that are not style preferences

**Money is integer micros, and `lib/format` is the only place it is divided.**
`Micros` is a branded type, so a `number` that has been through `/ 1e6`
somewhere in a component cannot be passed where micros are expected. An ESLint
rule rejects a literal `/ 1_000_000` outside `lib/format` and `lib/costSeries`.
`usdNumber()` is the one sanctioned conversion for a chart axis.

**Every number arrives in an envelope** — `{value, unit, attribution, estimated,
suppressed}` — and both of its markings are independent. `estimated` renders as
a `~` prefix; inferred attribution renders as a dotted underline *on the number
itself*, because numbers get screenshotted without the badge that qualified
them. A figure can be exact-attribution and estimated-cost at once.

---

## The design system: Ledger

`src/design/tokens.css`. Colours are named by role and the roles invert across
themes, so no component branches on light versus dark. Every colour ships an
`-rgb` companion for tints: `rgb(var(--severe-rgb) / 0.08)`.

- **Neutrals are warm graphite** — R > G > B on every step. Zinc and slate go
  the other way and are the strongest "generic dashboard" tell there is.
- **Accent "Beacon"** cobalt, deliberately non-semantic: green, amber and red
  are reserved for meaning, so the accent may not be one of them.
- **Five intents** — positive (teal-shifted, so it separates from amber for
  deuteranopes), warning, severe, critical, info.
- **Direction tokens** — `--dir-good` / `--dir-bad` / `--dir-flat`, bound to a
  metric's `betterDirection`, never to the sign of the change. A cost falling
  12% is good. The arrow always points at the numeric change; only the colour
  encodes the verdict.
- **Eight categorical series**, each with a `fill` and a `text` variant per
  theme — the colour you can fill a 200px band with is not one you can set 12px
  type in. Model colours are assigned by name (`lib/series.ts`), never
  positionally, so a model does not change colour when a cheaper one drops out
  of the range.
- Radii 2/4/6/8. 32px rows, 13px body, `tabular-nums` on every numeric cell.
- Geist Sans and Geist Mono are vendored as variable woff2 under
  `src/assets/fonts` (SIL OFL 1.1). No CDN — a third-party font request from a
  page showing a customer's spend is a data leak with a typographic excuse.

---

## The three components that decide whether the product is trusted

`src/components/trust/`, and the only ones with dedicated test suites.

**`<AttributionChip>`** — three 3×10px bars; the filled count is the rung (3
exact, 2 branch-inferred, 1 overlap-inferred, 0 outlined and dashed). The rungs
differ by saturation on one neutral hue. Exact is *not* green: confidence is not
quality, and colouring it green would say inferred spend is a failure rather
than the honest output of a ladder that ran out of evidence.

**`<CoverageBanner>`** — a threshold state machine, not a gradient. ≥95% is a
chip; 85–95% is one line; 70–85% is the full banner; below 70% it cannot be
dismissed. The copy leads with absolute money (`$1,842 unattributed`) because
that is a number someone can act on, and names causes as links.

**`<SuppressedCell>`** — the five null-ish states, kept apart: a measured zero,
no data (`—`), not applicable (`·`), suppressed (`⊘` on an inset well, so it
reads as a deliberately closed door), and unattributed (the number, dotted-
underlined). Conflating any two turns a policy decision into what reads as a
rendering bug.

---

## State lives in the URL

Date range, organisation, filters and sort are all query parameters
(`lib/urlState.ts`). Presets write absolute dates rather than a `range=30d`
token: "30 days" means a different window tomorrow, and a link someone pasted
into a thread has to still show the numbers they were arguing about.

The organisation travels as `?org=`. It is not an authorisation decision — the
backend resolves the slug against the caller's memberships and answers 404 for
one it cannot see, deliberately, so the UI must not turn that into a 403.

---

## Types

`src/api/types.ts` is hand-written. `manage.py spectacular` currently emits 56
errors: the analytics and onboarding views are plain `APIView`s with no
serializer, so drf-spectacular cannot infer a response body for any of them.
Once those views carry `@extend_schema`, this file should be generated from
`make schema` instead. Each block names the Python module it mirrors.

---

## Known gaps

- **No time-series endpoint.** Every analytics rollup collapses the window to
  one row, so the hero chart is built from the FOCUS page
  (`lib/costSeries.ts`), which is the only surface carrying a per-charge date.
  It states honestly when the page did not cover the window. A
  `GET /orgs/{slug}/cost-over-time` returning day-bucketed micros per model
  would replace it.
- **No auth endpoints.** `backend/accounts/urls.py` is an empty placeholder.
  `LoginView` posts to `/auth/realm` and `/auth/login`; the first degrades to
  the local-password branch on a 404. `resolve_realm()` in
  `accounts/auth_registry.py` already returns exactly what `RealmResponse`
  types.
- **Identity linking has no screen.** The coverage banner points unresolved
  identities at `/setup`, where the verify check explains the mismatch, because
  there is nowhere better to send them yet.
