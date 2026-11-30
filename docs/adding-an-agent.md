# Adding a CLI agent

Every agent we support today (Claude Code, Codex, Copilot CLI, Cursor,
OpenCode, Gemini CLI, dsh, Reasonix) was added by touching a small, fixed set
of registries rather than by teaching the receiver a new concept. The two
questions below decide which registries you touch; skipping straight to code
is how you end up with a tool that ingests but never bills, or bills but
never attributes a line of code.

## 1. Two questions, before any code

**Does it export OTLP, and in what shape?**

| Shape | Example | What it needs |
|---|---|---|
| Native, our shape | Gemini CLI | Nothing at the wire level — an event name in a known namespace, flat string attributes. Decoded directly. |
| Native, vendor shape | dsh | A **dialect** (`backend/otlp/dialects/`): one LogRecord per event, payload buried in a structured `body`. |
| Usage on **spans** | Goose | A trace dialect: the same seam, fed by `otlp/decode.py::decode_traces` — one usage-bearing span becomes one `<tool>.api_request` (`otlp/dialects/goose.py`). Everything else about the boundary (allowlist, no bodies, tenant from the key) is identical to the log path. |
| No OTLP at all | Reasonix | An **agent-side adapter**: something running on the developer's machine translates a proprietary protocol into OTLP before it ever reaches us. |

Codex looks like "native, our shape" too — flat attributes, an `event.name`
already prefixed `codex.` — but it isn't: see below. Verify against a real
request rather than trusting how flat the attributes look.

A dialect and an adapter solve the same problem — "this vendor's shape is not
ours" — at different ends of the wire. Prefer a dialect: it is server-side
code we can test without installing the vendor's CLI at all
(`test_otlp_dialects.py` builds LogRecords by hand). Reach for an adapter only
when there is genuinely nothing to decode server-side because the tool speaks
no OTLP whatsoever, or when redaction has to happen *before* the vendor's own
exporter batches the record — see dsh below, which needs both.

**Do not trust "the docs say it's our shape" over a real request.** Claude
Code was long treated as needing no dialect, on the strength of its metrics
(`claude_code.token.usage` really is prefixed). Its **log** records are not:
a real Claude Code session (`backend/tests/containers/claude_code/`) sets
`event.name` to a bare event — `api_request`, `user_prompt` — with the vendor
identification living only in the instrumentation scope name
(`com.anthropic.claude_code.events`), which the no-dialect acceptance check
in `decode.py` never looks at. Every log record was silently `rejected` until
`otlp/dialects/claude_code.py` started matching on scope name instead of
event-name prefix — the exact "ingests but never bills" failure mode this
whole document exists to prevent, and it shipped anyway because nobody ran
the real, published binary against the receiver until the container test
did. Verify a "native shape" claim against a captured real request before
building on it, the same as any dialect-needing vendor.

**A "field-for-field" OTLP field can still lie.** Codex's own tracing bridge
sets the OTLP `LogRecord.event_name` *field* to a Rust source location
(`"event otel/src/events/session_telemetry.rs:570"`), not the semantic name —
that lives in an `event.name` *attribute* instead, same as Claude Code's.
`decode._event_name()` checks the dedicated field first and returns as soon
as it is non-empty, so it never falls through to the attribute, and every
Codex log record was `rejected` the same way Claude Code's were.
`otlp/dialects/codex.py` reads `event.name` off the attribute directly rather
than trusting the field, and — since it is a dialect with its own explicit
allowlist — also closes a second real gap the container test found:
`codex.tool_result`'s own `arguments`/`output` attributes carry the full
shell command and its stdout regardless of `log_user_prompt`. A "flat
attributes, already-prefixed name" vendor can still need a dialect; the
`event_name` field specifically is worth checking by hand rather than
assumed correct.

**"Native shape" can also mean the signal is a span, not a log record.** Goose
(`crates/goose/src/otel/otlp.rs`) speaks completely standard OTLP, but its
per-request cost (`gen_ai.usage.input_tokens`, `gen_ai.provider.name`, ...)
lives on a trace **span**, confirmed by capturing a real export in
`backend/tests/agent_e2e/test_goose_container.py`. The receiver decodes spans
through the same dialect seam as logs (`otlp/decode.py::decode_traces`), so
the fix was a trace dialect (`otlp/dialects/goose.py`), not a special case.
Goose's log records still need the same scrutiny Codex's do — their
`event_name` field is a Rust source location and their token figures are
session-wide totals with no model attached; the spans are the billing signal.

**Does it speak Claude Code's hook protocol?**

| Protocol match | Example | What it needs |
|---|---|---|
| Field-for-field (Codex's hook engine is literally called `ClaudeHooksEngine`) | Codex, Copilot CLI | Nothing but a `CONFIG_PATHS` entry — `agent_configs.hook_config` generates the file. |
| Same events, different field names | Cursor, Reasonix (native hook), Goose | A rename in `cc_context.normalize_payload` (Goose needs exactly one: `working_dir` for `cwd` — its event names already match Claude's), plus (for Reasonix and Goose, whose file shapes are also different — Reasonix flat, Goose a two-file plugin directory) its own generator, `agent_configs.reasonix_settings` / `agent_configs.goose_hooks`. |
| No hook mechanism, loads plugins in-process | OpenCode, dsh | An **in-process adapter** (`opencode-tokenomics.js`, `dsh-tokenomics.mjs`) that reshapes the plugin's own callback data into the same JSON `cc_context.py` reads, then spawns it. One copy of the attribution logic stays in the repo either way. |

dsh needs a dialect for cost telemetry *and* an in-process adapter for line
attribution — the two questions are independent. Reasonix needs an
adapter-shaped answer to both: a dialect that validates its sidecar's output
(`otlp/dialects/reasonix.py` — a pass-through allowlist, not a translator,
because the sidecar runs on a developer's machine and its output is still an
assertion by an untrusted party), and a runtime sidecar for usage because
Reasonix's hook payloads carry no token counts at all.

## 2. The registries

In the order you will actually hit them:

- **`agent/hooks/cc_context.py`** — add the key to `KNOWN_AGENTS`. If the
  vendor's hook payload uses different field names, extend
  `normalize_payload` (see the Reasonix branch: `sessionId`/`event`/`toolName`
  are renames, not a reshape).
- **`backend/otlp/enrich.py`** — add the event-name prefix to
  `TOOL_BY_EVENT_PREFIX` (this is the single registry the no-dialect
  acceptance check in `decode.py` and dialect selection both read — see its
  own docstring on why it lives here and not in `dialects/`). Add the
  vendor's default provider to `PROVIDER_BY_TOOL` (empty string if the tool is
  genuinely multi-provider, like OpenCode). Add any vendor spelling of an
  existing provider to `PROVIDER_ALIASES` — never to the price book, which is
  keyed by our own provider name.
- **`backend/ingest/views.py`** — add the key to `KNOWN_TOOLS` so the hook's
  `tool` field validates.
- **`backend/otlp/dialects/`** — new module if the vendor needs one (see
  `dsh.py` for a structured-body translator, `reasonix.py` for a pass-through
  allowlist), added to `DIALECTS` in `dialects/__init__.py`. A dialect
  returns only flat attributes on its allowlist — never a body, never
  anything not explicitly kept. `Dialect.matches` is checked once per
  `scope_logs` block and should be cheap; `normalise` runs per record and may
  return `None` for event types you understand but do not bill or attribute
  on (that counts as `DecodedBatch.ignored`, not `rejected` — `rejected`
  feeds the OTLP partial-success count a customer's own collector tooling
  reads as "misconfigured").
- **`backend/onboarding/agents/<key>.py`** + **`BUILDERS`** in
  `onboarding/agents/__init__.py` — the setup-tab descriptor: install
  instructions, config snippets, a verify command. The order of `BUILDERS` is
  the order of the tabs.
- **`backend/onboarding/agent_configs.py`** — if the vendor speaks the shared
  hook shape, add it to `CONFIG_PATHS`, `WRITE_MATCHERS` and `EVENT_NAMES`. If
  it doesn't (Reasonix's flat, single-command-string shape), write its own
  generator alongside `reasonix_settings` rather than forcing a fifth branch
  into `hook_config`.

**The SPA needs no change.** `web/src/views/OnboardingView.vue`'s header
comment states this as an invariant: `GET onboarding/setup` returns one
declarative descriptor per agent, and there is deliberately no CLI name
anywhere in that file. If you find yourself editing it to add a tab, stop —
the descriptor belongs in `onboarding/agents/` instead.

## 3. Tests to extend

- **`test_onboarding.py`** — add the key wherever it asserts against the full
  agent list, and give the new module its own file
  (`test_onboarding_<key>.py`) if its snippet-rendering logic is nontrivial
  enough to want isolated fixtures, the way `test_onboarding_dsh.py` does
  rather than growing the shared file.
- **`test_multi_agent_facts_clickhouse.py`** — add the tool name to the
  agent list in `test_every_agent_the_decoder_knows_lands_and_keeps_its_name`
  and confirm cost sums correctly alongside the others.
- **`test_multi_agent_hook.py`** — add a payload shape (see the `payload()`
  helper) if the vendor's hook fields differ from Claude Code's, and add the
  key to the parametrized attribution tests.
- **`test_otlp_dialects.py`** — if you wrote a dialect, extend the acceptance
  matrix: a valid record decodes to the right event name and attributes, an
  unrecognised event type is ignored (not rejected), and nothing on the
  vendor's body reaches a row unless it is on the dialect's explicit
  allowlist.
- **`test_agent_hook_configs.py`** — if the vendor goes through
  `hook_config`, it is covered automatically (parametrized over
  `CONFIG_PATHS`); a vendor with its own generator needs its own assertions
  that snapshot and settle cover the same write matcher.
- **`backend/tests/agent_e2e/`** (marker `agent_container`) — worth adding
  only when the tool has a real headless/scriptable mode, since these tests
  run the actual published CLI in Docker rather than a fake. The pattern: a
  `Dockerfile` under `backend/tests/containers/<tool>/` pinning a specific
  vendor release (pre-1.0 or fast-moving packages get pinned harder — see the
  dsh and Reasonix Dockerfiles), a host-side fake LLM/capture server the
  containerised CLI talks to instead of the real vendor API, and a replay of
  whatever it exports through the real receiver, not a mock of it. These are
  `continue-on-error` in CI (`agent-containers` in
  `.github/workflows/ci.yml`) for exactly as long as the vendor pin is
  unstable, not indefinitely.

## 4. Invariants that bite here specifically

- **Tenant comes from the credential, never the payload.** A dialect or
  adapter never gets to assert `tenant.id`; the caller stamps it from the
  authenticated key regardless of what the vendor's export claims.
- **A dialect returns flat attributes only — never a body.** `Canonical` has
  no `body` field on purpose. If a vendor's structured payload has a field
  you have not explicitly reviewed and allowlisted, it does not reach the
  row, full stop. Re-attaching "just to be safe" undoes the decision the
  dialect exists to make.
- **Cost is derived, never trusted.** Whatever cost figure the vendor reports
  (dsh emits none; Reasonix's own billing display exists but is never read)
  goes nowhere near `cost_usd_derived_micros`. It is computed from our own
  dated price table, keyed by `provider`/`model`, and the vendor's number —
  when there is one — is reconciliation input only.
- **`reasoning_billed_in_output` when a vendor's output count already
  includes reasoning.** DeepSeek's `completion_tokens` bills reasoning as
  part of output with no separate line item; pricing a `reasoning` token
  count on top of that double-counts. Set the attribute rather than silently
  dropping the reasoning count — `enrich_event` still records the true count
  in `tokens_reasoning`, it just excludes it from the priced total.
- **Provider must be on the event for a multi-provider agent.** `PROVIDER_BY_TOOL`
  is only the fallback. dsh and Reasonix can each run more than one model
  provider behind the same tool name, so `derived_cost_micros` prefers
  whatever `provider` attribute the event (or the dialect that produced it)
  carries. Getting this wrong prices every DeepSeek request as if it were
  Anthropic, or vice versa, with no error anywhere.
- **The hook and any sidecar must never fail the developer's session.**
  Bounded git/network timeouts, exit 0 unconditionally, spool to disk and
  retry rather than block. A telemetry path that can fail a tool call is
  worse than no telemetry — this is invariant #10 in `CLAUDE.md` and it
  applies to every adapter and sidecar the same as it applies to
  `cc_context.py` itself.
- **A fork inherits code, not a guarantee.** Qwen Code forked Gemini CLI and
  kept most of its telemetry shape (`otlp/dialects/qwen_code.py`), but
  renamed the event prefix (`qwen-code.` vs `gemini_cli.`), the env var
  family (`QWEN_TELEMETRY_OTLP_*`), and — per its own docs, not confirmed
  live — some tool-hook names back to Claude's own spelling while leaving
  session-boundary events dotted and lowercase. Surveying six agents this
  round (`plans/` aside, see this stream's own report) turned up the same
  pattern repeatedly: "it's a fork of X" is a reason to start from X's
  dialect, never a reason to skip verifying against the fork's own binary.
  When that verification genuinely cannot happen in the time available, say
  so in the descriptor's own notes and the dialect's docstring — not just in
  a commit message — so the gap travels with the code, not just its history.
- **"Sequential" is an assumption `cc_context.py` used to make, not a
  guarantee every hook engine keeps.** Claude Code, Codex, Copilot CLI and
  Cursor all run one hook at a time; Kimi CLI's own hook engine
  (`src/kimi_cli/hooks/engine.py`) runs every hook registered for one event
  in parallel (`asyncio.gather`) and dispatches `PostToolUse` fire-and-forget
  on top of that. Wiring `cc_context.py` to more than one Kimi CLI event
  surfaced a real spool/flush race — `flush()` used to read `spool.jsonl`
  then `unlink()` it, so a concurrent `spool()` call between those two lines
  had its write silently deleted — fixed by renaming the spool file
  atomically before draining it (`backend/tests/test_hook_spool_flush.py`
  pins the fix). `GIT_TIMEOUT_S` was also raised from 2.0s to 3.0s: several
  `git` subprocesses bursting at once under a loaded machine occasionally
  missed the old budget, resolving no repo at all for that call. Both were
  found by a container test, not written speculatively — a hook or sidecar
  that assumes it is the only thing running is a claim worth checking
  against the real binary, the same as any wire-shape claim. The concurrent
  dispatch itself is now narrowed with a per-repository advisory file lock
  (`_repo_git_lock`, `<TOKENOMICS_STATE_DIR>/locks/<hash of repo root>.lock`,
  bounded wait, falls through to running unlocked on timeout rather than
  dropping the record) — but that lock alone did not close the container
  test's flake. Instrumenting a real run's `git` calls with timing and
  results found the actual proximate cause: a bind-mounted worktree owned by
  a different uid than the container's user trips git's own "detected
  dubious ownership" refusal on the very first `git` call of a session, and
  unhandled that refusal is identical for every later call in the same
  session — not an occasional miss, a total one, and not a timeout at all
  (it fails in milliseconds). `_git` now applies git's own documented
  remedy — `git config --global --add safe.directory <path>`, using the
  exact path git names in its own error text, never a wildcard — once per
  offending path per process, and retries the one call that tripped it
  (`_trust_and_retry`, `backend/tests/test_hook_git_safe_directory.py`).
  This is not a container-only artifact either: a dev container, a repo
  cloned as root and run as another user, or some CI runners hit the same
  check on a real developer's machine. Both fixes were verified the same
  way — `test_kimi_cli_container.py` run five times in a row went from
  roughly 1-in-5 flaking to 5/5 (and 8/8 with debug instrumentation
  attached).

## 5. Wiring your agent into the doctor

`cc_context.py --doctor` (add `--json` for a machine-readable report) is the
agent-side self-diagnosis: credentials, endpoint reachability, the state
directory, the upload spool, git, the Python interpreter, and — the part that
matters for a new agent — whether each supported CLI's own config file
actually mentions this hook. It always exits 0 and never touches the network
for anything beyond one bounded `POST {"records": []}` to prove the endpoint
is reachable.

Adding a new agent means adding one entry to `DOCTOR_PROBE_ROOTS` in
`cc_context.py`: the file (or ordered list of candidate files, first match
wins) where the vendor's own hooks configuration would live, paired with a
short label. The check is two-stage — does the file exist, and does it
mention `cc_context.py` — because those are different failures with
different fixes: a missing file means the agent was never configured for
Tokenomics at all, while a file that exists but says nothing about this hook means
it is configured for something else (or stale, from before the hook was
added).

The hook is standalone and cannot import `onboarding/agent_configs.py`, so
`DOCTOR_PROBE_ROOTS` is a hand-duplicated constant, the same situation
`UNSCOPED` is already in. `backend/tests/test_hook_doctor.py`'s probe-root
agreement tests read the constant back out of the hook's own source (the
same regex-on-source-text approach `test_repo_scoping.py` uses for
`UNSCOPED`) and compare it against whatever authoritative path the agent's
own descriptor or `agent_configs.py` constant declares — extend that test
class with your agent's own comparison, not just a new dict entry with
nothing checking it stays in sync.

Finally, if your onboarding descriptor configures this hook at all, set
`verify.command` to run your smoke command *and* the doctor, e.g.:

```python
command=f'yourcli -p "hello from Tokenomics" && python3 {HOOK_PATH} --doctor',
```

A "hello from Tokenomics" reply only proves the CLI itself runs; it says nothing
about whether the hooks block that carries repository and branch context
ever reaches this file. If the agent has no hook wired at all, leave
`verify.command` as the smoke test alone rather than pointing it at a
doctor check that can only ever report "not configured."
