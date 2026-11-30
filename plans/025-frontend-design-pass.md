# 025 — Frontend design pass: from internal tool to commercial product

**Status:** TODO
**Written against:** `1376fd6`+ (main, post-CodeBurn adoption)

## Why

The product measures money that people make budget decisions from, and the UI does not
carry that weight yet. Verified by logging into the running dev app against seeded demo
data, plus a full design-system audit. Two of the findings are not "ugly" — they are
broken:

* The spend-flow Sankey clips **every** repository label (`github.com/acme/chec…`),
  overlaps four model labels on top of each other, renders ribbons as undifferentiated
  brown mud, shows **no dollar values at all**, and wastes half its panel on a
  permanently-empty "Production agents" chart.
* `CoverageBanner` — the component that tells a reader a third of the money is
  unattributed — **is mounted nowhere**. `OverviewView.vue:2-5` says it "sits above the
  chart deliberately … the failure mode this whole screen is arranged to prevent", and
  the template never renders it. `PullRequestsView.vue:3-6` promises it too. Fully
  built, fully tested, dead.
* `PageHeader` takes an `org` prop; `RepositoriesView.vue:89` and
  `SubjectDetailView.vue:58` pass `:eyebrow=`, so those two pages silently lose their
  org label.
* `shortModel()` (`web/src/lib/series.ts:67-75`) strips both the `anthropic.`/`mistral.`
  vendor prefix and the `-v1:0` suffix, so `claude-sonnet-4-6-20260115` and
  `anthropic.claude-sonnet-4-6-v1:0` collapse to the identical label `sonnet-4-6`. The
  Models table shows two rows called `sonnet-4-6` and two called `mistral-large-2512`
  with no way to tell them apart.
* `MetricValue` has no `ratio` branch, so a 0.42 hit rate would print `0`. `ModelsView`
  works around it locally **four times**.

Beneath that, the system has drifted: **9 hand-rolled button styles across 7 different
control heights**, **3 incompatible table styles** (plus a fourth one-off), `KpiTile`
used once while three visually identical tiles sit beside it hand-rolled, the dark
palette duplicated verbatim in two 40-line blocks, hard-coded light-theme hex fallbacks
that flash a white tooltip in dark mode, and a row-hover in five tables that is a
1/255 colour difference on light (invisible).

## Research basis

Numbers below come from primary sources (design-system token packages and source, not
blog posts): IBM Carbon `@carbon/type` + `_data-table.scss`, GitHub Primer
`Table.module.css`, Grafana `TableNG/constants.ts`, Material `_data-table-theme.scss`,
Shopify Polaris `polaris-tokens`, Atlassian `@atlaskit/tokens`, Adobe
`spectrum-design-data`, Stephen Few's bullet-graph spec and *Common Pitfalls* PDFs, the
UK GSS/ONS + Eurostat + StatCan + Census flag vocabularies, and the vendor docs for
AWS Cost Anomaly Detection / Vantage / Power BI Key Influencers.

Two claims we will **not** repeat anywhere in docs or UI copy, because they have no
primary source: the "10-second dashboard rule" and any "no more than N panels" rule.
Few's actual argument is single-screen simultaneity plus the four-chunk short-term
memory limit; cite that instead.

---

## P0 — Broken things (do first, they are the "not commercial" smell)

### 1. Rebuild the spend-flow Sankey

**Layout.** One full-width chart, not two half-width ones. The People/Agents split
becomes a segmented control in the panel rail (`People · Production agents`) with the
mode in the URL (`?flow=`) like every other piece of view state in this app — today
`activeId` is component-local, the only exception. An agent mode with no data shows
`StateBlock`'s empty state, not a dead half-panel.

**Labels — the clipping fix.** Reserve the right gutter in the series options
(`right:` sized for the longest right-hand label at 11px, ~220px) and set terminal-node
labels to `position: 'left'`/`'inside'` so they cannot leave the plot area; add
`label.overflow: 'truncate'` with `label.width` and the full name in the tooltip
(Carbon's documented rule for over-long column titles: truncate, full text on hover).

**Labels — the content fix.** Repository nodes render as `acme/checkout`, never
`github.com/acme/checkout` — strip the host, it is constant across every row. Model
nodes render through a **fixed** `shortModel()` (see item 3) plus the value:
`Opus 5 · $8,944`. A spend diagram must show money; Few's precision rule says show
`$8.9k` at this size and keep the cents for the detail view and the export.

**Ribbons.** `lineStyle.color: 'source'` (not `'gradient'`), opacity ~0.22 at rest —
the current 0.35 gradient over 16 crossing ribbons is what makes the brown. Keep
`emphasis.focus: 'adjacency'` and add a `blur` state that drops non-adjacent ribbons to
~0.06 so hovering actually isolates a flow.

**Small flows.** Nodes below ~2% of the side total fold into the existing
`__other__` node rather than rendering as unreadable slivers with colliding labels
(the fold already exists server-side; the threshold is the new part).

**Consider the alternative.** If, after the above, 8×8 still reads poorly in a 320px
band, ship the ranked **flow table** instead — model → repo rows with an inline
proportion bar — and keep the Sankey for a full-width drill-in. Decide from the
rendered result, not in advance. (Sankey-specific option values and the "when a Sankey
is wrong" guidance are in the research notes handed to the executor.)

### 2. Mount `CoverageBanner`

Above the hero chart on Overview and above the table on Pull requests, exactly where
both files' own docstrings say it belongs. No component changes — it is already
threshold-driven (`≥95% chip · 85-95 line · 70-85 dismissible banner · <70 blocking`)
and already tested.

### 3. Fix the model-label collision

`shortModel()` keeps a hosting-platform marker instead of discarding it:
`anthropic.claude-…-v1:0` → `Sonnet 4.6 · Bedrock`, `mistral.…-v1:0` →
`Mistral Large · Bedrock`. Two rows that are genuinely two different price rows must
never share a label. Add the regression test the current behaviour lacks.

### 4. `MetricValue` learns `ratio`

Add the branch (`unit: 'ratio'` → `formatPercent(value * 100, 1)`, suppressed/no-data
states unchanged) and delete the four local workarounds in `ModelsView`.

### 5. `:eyebrow` → `:org`

Two-character fix in `RepositoriesView.vue:89` and `SubjectDetailView.vue:58`. Add a
`PageHeader` spec asserting the eyebrow renders, so a prop rename can't silently kill
it again.

### 6. Stop showing developer-facing internals to users

`SeatsView`'s quota empty state prints `agent/readers/quota_probe.py reads a
best-effort signal from each vendor's own undocumented usage endpoint … see
docs/local-readers.md`. Rewrite as product copy ("No quota data yet — quota appears
once a developer machine has synced at least once") with the setup path as a link, not
a filename. Sweep every other empty state for the same class of leak.

### 7. Empty columns and blob avatars

`ModelsView` renders three all-em-dash columns (`Tool calls / session`,
`Tool failure rate`, `Edited lines`) whenever the session aggregates are absent — hide
a column that is empty for every row in the window, and say so in a footnote
(`3 columns hidden: no tool-call data in this range`). `DeveloperAvatar`'s
initials-fallback currently reads as a broken image; give it a real derived-initials
treatment on `--surface-inset` with a hairline ring.

---

## P1 — Consolidate the system

### 8. One table

A single `DataTable` (or, minimally, one shared `table.css` layer) replacing the three
styles. Ship Carbon's density ladder at **32 / 40 / 48px** rows, default 40px on
detail screens and 32px on the dense analytical tables; header **14px semibold,
sentence case, on the inset tint** with muted ink promoted to strong ink when that
column is the active sort (Primer's free sort indicator). Bottom hairline only, no
zebra. Money columns right-aligned with `tabular-nums`; identifiers (PR number, repo,
session id) left-aligned — they are not quantities (Few). Hover: **two alphas, one per
theme** — Primer ships 10% light / 20% dark, and our current five Style-B tables use a
1/255 delta that is invisible on light. Reserve 22px of header width for the sort icon
unconditionally so hovering doesn't reflow (Grafana's `HEADER_ICON_SPACE`). Sticky
`<th>` with an opaque background and a 1px hard `box-shadow` toggled on scroll — a rule,
not a blurred elevation. Every table's empty state goes through `StateBlock`, deleting
the seven hand-rolled `<p class="py-10 text-center">` copies.

### 9. One tile, one button set, one control height ladder

`KpiTile` absorbs the three hand-rolled twins on Overview and the copies in
`SeatsView`/`SessionDetailView`/`PlanCycles`/`SubjectDetailView` (that last one also
hard-codes `6px` instead of `--r-lg` and uses `surface-raised`). Deltas get an
**invertible direction** — cost going up is bad, savings going up is good (Grafana's
`Inverted` percent-change mode, Datadog's `increase_good`); today direction is bound to
`betterDirection` in tokens but the tiles are hand-rolled around it. `AppButton` gains
the two variants the bespoke buttons actually needed (`segmented`, `icon`), and the
nine one-offs collapse onto it. Control heights snap to the token ladder — today the
app ships 22, 24, 26, 28, 30, 32 and 36px.

### 10. Type and spacing rhythm

The practical scale is four steps (11/12/13/14) plus 20px and 26px; `--fs-lg`, `--fs-xl`
and `--fs-3xl` are unused in scoped CSS. Keep the four, formalise the two display
sizes, delete or document the rest. Page containers settle on one gap (`gap-5`), not
three. Fix the numerals bug: `.tnum`/`.num` set `font-feature-settings: 'tnum'`, which
**replaces** the body's `'cv11'`, so every number renders with a different `a` than its
label — must be `'cv11', 'tnum'`. And since `body` is already `tabular-nums`, the
classes' stated purpose is void; keep them for alignment only and say so.

### 11. Token hygiene

Collapse the two verbatim-duplicated dark blocks (`tokens.css:79-123` and `:128-170`)
into one shared declaration list. Delete `textFor()` and the 16 unused
`--series-N-text-rgb` tokens, or use them. Define `--control-h-md` (referenced with a
magic fallback in `SettingsView`) or remove the reference. Replace the two hard-coded
light-theme hex fallback palettes in the chart components with a single shared
`readPalette()` helper — one module, one set of fallbacks that are theme-correct — and
add the `matchMedia('(prefers-color-scheme: dark)')` listener both charts are missing,
so an OS theme flip while `choice === 'system'` actually repaints the canvas.

### 12. Numbers that bypass the trust layer

`SeatsView:89,133,134` renders money through `formatUsd(micros(...))` raw — no
envelope, no `~`, no suppression state — on the one screen whose entire point is a
money verdict per person. `PullRequestsView:207-215` and `OverviewView:102-112`
**synthesise fake `Metric` objects inline** with `attribution: {}`, discarding
attribution and one of the two `suppressed` flags. `SettingsView:843-851` writes a bare
em-dash instead of `SuppressedCell state="no-data"`. All of these route back through
`MetricValue`; where the backend genuinely doesn't send an envelope, the fix is in the
serializer, not the template.

---

## P2 — Polish that reads as "commercial"

### 13. Overview information architecture

Reorder to the pattern every studied product shares: **status/alerts → KPI row with
comparison delta → one trend chart → ranked breakdown tables → detail**. Concretely:
`CoverageBanner` (item 2) and the recommendations count move above the hero chart;
tables sort by spend descending by default everywhere (Vantage's rule for a cost
product); the tool-acceptance table gains an inline proportion bar for its rate column.

### 14. Headline driver sentence — gated

`Daily spend — biggest driver: Opus 5 in acme/checkout, +61%` above the hero chart, but
only when a single driver clears a **materiality gate**: Vantage names a specific
resource only above 50% of the change. Below the gate, degrade to AWS Cost Anomaly
Detection's shape — a ranked list of dimension tuples with dollar contributions — and
ship a real empty state that suppresses the sentence entirely (Power BI's
hidden-summary behaviour). Suppress a percentage delta whose prior-period denominator
is below a published floor; render `new`, never `∞`.

### 15. Marker vocabulary, written down

`estimated` and `suppressed` stay **two orthogonal markers, never merged** — the
CDC/StatCan precedent is explicit that a precision flag and a privacy flag are
different claims. Keep the `~` and the `⊘` well, add a visible legend near the tables
rather than a hidden footnote, and adopt the US Census `(D)` guarantee wording for
suppressed rows: *withheld to avoid disclosing an individual — included in the totals
above*. That sentence is exactly invariant 11 in the reader's language. Never
superscript, never a bare `*` (UK GSS accessibility ruling: screen readers drop them).

### 16. In-cell distribution

Proportion bars for share-of-total columns (max-normalised to the column). For
spend-vs-budget on `PlanCycles`, a **bullet graph** to Few's published spec — featured
bar at 1/3 the container thickness, at most three qualitative bands, and the band order
**reversed** because for cost low is good, which is Few's own documented exception.
Add the actual-vs-projected split segment for month-to-date against cycle end.

---

## Files

Rewrites: `web/src/components/charts/SpendFlowChart.vue`, `web/src/lib/spendFlow.ts`,
`web/src/lib/series.ts` (shortModel + a shared `readPalette`),
`web/src/components/trust/MetricValue.vue`, `web/src/design/tokens.css`,
`web/src/design/index.css`.
New: `web/src/components/ui/DataTable.vue` (+ spec), `web/src/components/ui/ProportionBar.vue`,
`web/src/components/charts/palette.ts`.
Touched broadly: every view under `web/src/views/` for the table/tile/button
consolidation; `OverviewView.vue` and `PullRequestsView.vue` for the coverage banner.

## Verification

* `make check` green (backend 2182 + web suite), plus `pnpm exec prettier --check src`
  — prettier is part of `web-lint` and has been missed twice.
* New specs: `PageHeader` renders the eyebrow; `shortModel` distinguishes Bedrock twins;
  `MetricValue` renders a ratio; `SpendFlowChart` truncates rather than clips and folds
  sub-threshold nodes; `DataTable` sort/hover/empty behaviour.
* Re-shoot the four screens in both themes at 1600×1000 and compare against the
  before-shots in this plan's PR: Overview, Models, Repositories, Seats.
* Manual: hover a ribbon and confirm non-adjacent flows dim; flip the OS theme with the
  app on `system` and confirm the charts repaint.
